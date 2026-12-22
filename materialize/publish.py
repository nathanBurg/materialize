"""Publish models under parts/<sha>/<part>/ and each slice as its own version.

Slice versions live at parts/<sha>/<part>/<printer>/slices/<gcode-sha256[:12]>/.
The printer folder comes from the preset recorded when the job was sliced.
"""

import json
import os
import subprocess
from pathlib import Path

from materialize import jobs
from materialize.errors import CommandError
from materialize.glb import dump_json
from materialize.meta import bed_type, repo_root, sha256_bytes, tool_versions
from materialize.slice import gcode_printer_model

MODELS = ("model.step", "model.stl", "model.3mf", "model.glb")
PART_SIDECARS = ("model.step", "model.stl", "model.glb")


def _commit_sha(repo: Path | None) -> str:
    from materialize.snapshot.gitio import resolve_commit

    forced = os.environ.get("MATERIALIZE_GIT_SHA", "").strip().lower()
    if len(forced) == 40 and all(char in "0123456789abcdef" for char in forced):
        return forced
    if forced and any(char not in "0123456789abcdef" for char in forced):
        raise CommandError("MATERIALIZE_GIT_SHA must be a hexadecimal commit sha")
    return resolve_commit(repo or repo_root(), forced or "HEAD")


def checkout_of(path: Path) -> Path | None:
    """The git checkout that contains this file or directory, or None."""
    start = Path(path).resolve()
    if start.is_file():
        start = start.parent
    try:
        out = subprocess.check_output(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    text = out.strip()
    return Path(text).resolve() if text else None


def is_dirty(root: Path | None = None) -> bool:
    try:
        out = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=root or repo_root(),
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return False
    return bool(out.strip())


def publish(
    job_dir: Path,
    store,
    allow_dirty: bool = False,
    repo: Path | None = None,
    parts_prefix: str | None = None,
    runs_prefix: str | None = None,
    plan: Path | None = None,
) -> dict:
    job_dir = Path(job_dir)
    job = jobs.load(job_dir)
    view = _load_view(job_dir)
    assembly = bool(view and view.get("kind") == "assembly")
    if job["status"] == "draft" and not assembly:
        raise CommandError("approve the design before publishing")
    if not allow_dirty and is_dirty(repo):
        raise CommandError("working tree is dirty; commit the design or pass --allow-dirty")
    if assembly:
        return _publish_assembly(
            job_dir, job, view, store, allow_dirty=allow_dirty, repo=repo, parts_prefix=parts_prefix, plan=plan
        )
    sha = _commit_sha(repo)
    part_prefix = f"{(parts_prefix or _key_prefix('parts')).strip('/')}/{sha}/{job['name']}"
    planned: list[tuple[str, bytes]] = []
    model_files = {}
    for name in MODELS:
        path = job_dir / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        planned.append((f"{part_prefix}/{name}", data))
        model_files[name] = {"sha256": sha256_bytes(data), "bytes": len(data)}
    if "model.3mf" not in model_files:
        raise CommandError("model.3mf is missing")
    slice_info = job.get("slice") or {}
    printer = ""
    slice_prefix = ""
    slice_reference = None
    gcode_path = job_dir / "job.gcode.3mf"
    if gcode_path.is_file():
        printer = (slice_info.get("printer") or "").strip()
        if not printer:
            raise CommandError("slice the job before publishing gcode; no printer preset is recorded")
        if printer in {".", ".."} or "/" in printer or "\\" in printer:
            raise CommandError(f"invalid printer preset {printer!r}")
        header = gcode_printer_model(gcode_path)
        machine = ((slice_info.get("profile_names") or {}).get("machine") or "").strip()
        if not machine:
            machine = ((slice_info.get("profiles") or {}).get("machine") or {}).get("name") or ""
        if header and not _header_agrees(header, printer, machine):
            raise CommandError(
                f"gcode printer_model {header} does not match recorded preset {printer}"
            )
        gcode = gcode_path.read_bytes()
        digest = sha256_bytes(gcode)
        slice_prefix = f"{part_prefix}/{printer}/slices/{digest[:12]}"
        slice_reference = {"printer": printer, "sha12": digest[:12], "key": f"{slice_prefix}/job.gcode.3mf"}
        slice_files = {"job.gcode.3mf": {"sha256": digest, "bytes": len(gcode)}}
        planned.append((f"{slice_prefix}/job.gcode.3mf", gcode))
        preview = job_dir / "preview.png"
        if preview.is_file():
            image = preview.read_bytes()
            slice_files["preview.png"] = {"sha256": sha256_bytes(image), "bytes": len(image)}
            planned.append((f"{slice_prefix}/preview.png", image))
        slice_meta = {
            "part": job["name"],
            "git_sha": sha,
            "printer": printer,
            "profile_names": slice_info.get("profile_names") or {},
            "profiles": slice_info.get("profiles") or {},
            "bed_type": slice_info.get("bed_type") or bed_type(),
            "estimated_seconds": slice_info.get("estimated_seconds"),
            "estimated_grams": slice_info.get("estimated_grams"),
            "printer_model": header or slice_info.get("printer_model") or "",
            "warnings": slice_info.get("warnings") or [],
            "process_overrides": slice_info.get("process_overrides") or {},
            "bosses": slice_info.get("bosses") or [],
            "tools": tool_versions(),
            "files": slice_files,
        }
        if job.get("part_id"):
            slice_meta["part_id"] = job["part_id"]
        planned.append((f"{slice_prefix}/meta.json", _body(slice_meta)))

    if view:
        view_body = _published_view(view, sha, store.read(f"{part_prefix}/view.json"), slice_reference)
        planned.append((f"{part_prefix}/view.json", view_body))
        model_files["view.json"] = {"sha256": sha256_bytes(view_body), "bytes": len(view_body)}
    part_meta = {
        "part": job["name"],
        "git_sha": sha,
        "params": job.get("params") or {},
        "tools": tool_versions(),
        "files": model_files,
    }
    if allow_dirty and is_dirty(repo):
        part_meta["dirty"] = True
        part_meta["diff_sha256"] = worktree_diff_sha256(repo)
    _keep_slice_reference(part_meta, store.read(f"{part_prefix}/meta.json"), slice_reference)
    planned.append((f"{part_prefix}/meta.json", _body(part_meta)))

    _commit(store, planned)
    names = sorted({key.rsplit("/", 1)[-1] for key, _data in planned if not key.endswith("/meta.json")})
    return {
        "prefix": slice_prefix or part_prefix,
        "part_prefix": part_prefix,
        "slice_prefix": slice_prefix,
        "files": names,
        "git_sha": sha,
        "printer": printer,
    }


def _publish_assembly(
    job_dir: Path,
    job: dict,
    view: dict,
    store,
    allow_dirty: bool,
    repo: Path | None,
    parts_prefix: str | None = None,
    plan: Path | None = None,
) -> dict:
    """Publish view.json and each part mesh under parts/<sha>/<assembly>/."""
    sha = _commit_sha(repo)
    name = view.get("name") or job["name"]
    prefix = f"{(parts_prefix or _key_prefix('parts')).strip('/')}/{sha}/{name}"
    document = json.loads(json.dumps(view))
    document["git_sha"] = sha
    planned: list[tuple[str, bytes]] = []
    files = {}
    for part in document.get("parts") or []:
        mesh = str(part.get("mesh") or "")
        _check_relative(mesh)
        mesh_path = job_dir / mesh
        part_dir = mesh_path.parent
        rel_dir = Path(mesh).parent.as_posix()
        if not (part_dir / "model.glb").is_file():
            raise CommandError(f"{part.get('id') or mesh} is missing model.glb")
        for filename in PART_SIDECARS:
            path = part_dir / filename
            if not path.is_file():
                continue
            data = path.read_bytes()
            rel_key = f"{rel_dir}/{filename}" if rel_dir != "." else filename
            planned.append((f"{prefix}/{rel_key}", data))
            files[rel_key] = {"sha256": sha256_bytes(data), "bytes": len(data)}
    view_body = dump_json(document)
    planned.append((f"{prefix}/view.json", view_body))
    files["view.json"] = {"sha256": sha256_bytes(view_body), "bytes": len(view_body)}
    plan_path = plan or job.get("plan_path") or view.get("plan_path")
    if not plan_path:
        raise CommandError("assembly publish requires --plan or a plan_path in the job or view")
    root = (repo or repo_root()).resolve()
    path = (root / plan_path).resolve()
    if root not in path.parents or not path.is_file():
        raise CommandError(f"plan must be a file inside the repository: {plan_path}")
    digest = sha256_bytes(path.read_bytes())
    plan_reference = {"path": path.relative_to(root).as_posix(), "sha256": digest, "sha12": digest[:12]}
    placement = _body({
        "schema": 1,
        "assembly": name,
        "commit": sha,
        "plan": plan_reference,
        "placements": [
            {"id": part["id"], "transform": part["transform"]}
            for part in document.get("parts", [])
            if "transform" in part
        ],
    })
    planned.append((f"{prefix}/placement.json", placement))
    previous_meta = store.read(f"{prefix}/meta.json")
    if previous_meta is None or "placement.json" in json.loads(previous_meta).get("files", {}):
        files["placement.json"] = {"sha256": sha256_bytes(placement), "bytes": len(placement)}
    meta = {
        "part": name,
        "kind": "assembly",
        "git_sha": sha,
        "params": job.get("params") or {},
        "tools": tool_versions(),
        "files": files,
    }
    if allow_dirty and is_dirty(repo):
        meta["dirty"] = True
        meta["diff_sha256"] = worktree_diff_sha256(repo)
    planned.append((f"{prefix}/meta.json", _body(meta)))
    _commit(store, planned)
    names = sorted(key for key in files if key != "view.json")
    return {
        "prefix": prefix,
        "part_prefix": prefix,
        "slice_prefix": "",
        "files": names,
        "git_sha": sha,
        "printer": "",
        "kind": "assembly",
    }


def publish_run(store, run_id: str, run_dir: Path, runs_prefix: str | None = None) -> None:
    run_dir = Path(run_dir)
    prefix = (runs_prefix or _key_prefix("runs")).strip("/")
    for path in sorted(run_dir.rglob("*")):
        if path.is_file():
            key = f"{prefix}/{run_id}/{path.relative_to(run_dir).as_posix()}"
            store.put(key, path.read_bytes())


def _key_prefix(name: str) -> str:
    from materialize.config import configured_prefix

    return configured_prefix(name).strip("/")


def worktree_diff_sha256(root: Path | None = None) -> str:
    """Hash of the tracked diff plus untracked file contents."""
    root = root or repo_root()
    chunks = []
    try:
        chunks.append(subprocess.check_output(["git", "diff", "HEAD"], cwd=root, stderr=subprocess.DEVNULL))
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        chunks.append(b"")
    try:
        status = subprocess.check_output(
            ["git", "status", "--porcelain", "-uall"],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        status = ""
    for line in status.splitlines():
        if not line.startswith("??"):
            continue
        rel = line[3:].strip().strip('"')
        path = root / rel
        if path.is_file():
            chunks.append(rel.encode())
            chunks.append(path.read_bytes())
    return sha256_bytes(b"\0".join(chunks))


def _header_agrees(header: str, printer: str, machine: str) -> bool:
    text = header.strip().lower()
    if not text:
        return True
    machine_l = machine.lower()
    if printer in {"x1c", "x1"} or "x1" in machine_l:
        return "x1" in text
    if printer == "a1" or ("a1" in machine_l and "mini" not in machine_l):
        return "a1" in text and "mini" not in text
    if printer == "p1s" or "p1s" in machine_l:
        return "p1s" in text
    return bool(machine_l) and text in machine_l


def _body(meta: dict) -> bytes:
    return dump_json(meta)


def _load_view(job_dir: Path) -> dict | None:
    path = Path(job_dir) / "view.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text())


def _published_view(view: dict, sha: str, existing: bytes | None, reference: dict | None) -> bytes:
    document = json.loads(json.dumps(view))
    document["git_sha"] = sha
    _keep_slice_reference(document, existing, reference)
    return dump_json(document)


def _keep_slice_reference(document: dict, existing: bytes | None, reference: dict | None) -> None:
    # Part metadata is immutable while additional slices get versioned keys.
    if existing is not None:
        current = json.loads(existing)
        if "slice" in current:
            document["slice"] = current["slice"]
        else:
            document.pop("slice", None)
    elif reference is not None:
        document["slice"] = reference


def _check_relative(mesh: str) -> None:
    path = Path(mesh)
    if not mesh or path.is_absolute() or ".." in path.parts:
        raise CommandError(f"invalid mesh path {mesh}")


def _commit(store, planned: list[tuple[str, bytes]]) -> None:
    """Reject every conflicting key before writing any of them."""
    staged = []
    for key, data in planned:
        digest = sha256_bytes(data)
        current = store.read(key)
        if current is None:
            staged.append((key, data))
        elif sha256_bytes(current) != digest:
            raise CommandError(f"{key} already exists with different content")
    for key, data in staged:
        store.put(key, data)
