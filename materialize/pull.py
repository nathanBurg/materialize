"""Fetch published parts and commit snapshots, and list what the store holds.

Every downloaded file is checked against the sha256 in `meta.json`,
`manifest.json`, or `files.json`. When both manifests exist they must
agree. Files land in a temporary directory and move into `--out` only
after every check passes, so a failure leaves the destination unchanged.
The store itself is only read.
"""

import json
import os
import shutil
import tempfile
from pathlib import Path

from materialize.errors import CommandError
from materialize.meta import sha256_bytes
from materialize.storage import validate_object_key

_HEX = set("0123456789abcdef")


def pull_part(store, settings, name: str, sha: str, out: Path, printer: str = "", slice_id: str = "") -> dict:
    name = _safe_segment(name, "part")
    sha = _resolve_sha(store, settings.prefixes["parts"], sha, name)

    def build(staging: Path) -> dict:
        prefix = f"{settings.prefixes['parts']}/{sha}/{name}"
        meta_key = f"{prefix}/meta.json"
        meta_bytes = _read(store, meta_key)
        meta = _json_object(meta_bytes, meta_key)
        files = _file_map(meta, meta_key)
        written = [_write_verified(store, staging, prefix, "meta.json", meta_bytes, None)]
        for rel, info in sorted(files.items()):
            written.append(_write_verified(store, staging, prefix, rel, None, info))
        slices = []
        if printer or slice_id:
            slices = _pull_slices(store, staging, prefix, printer, slice_id)
        return {
            "kind": meta.get("kind") or "part",
            "name": name,
            "sha": sha,
            "prefix": prefix,
            "files": written,
            "slices": slices,
        }

    return _publish_tree(out, build)


def pull_snapshot(store, settings, sha: str, out: Path, prefix: str = "") -> dict:
    sha = _full_sha(sha)
    roots = [prefix.rstrip("/")] if prefix else _snapshot_roots(settings)
    for root in roots:
        validate_object_key(root, "snapshot prefix")
    candidates = (f"{root}/{sha}" for root in roots)
    legacy = (f"{root}/{sha[:7]}" for root in roots)

    def locations():
        yield from candidates
        if not prefix:
            for row in _read_history(store, settings):
                if row.get("sha") == sha and row.get("prefix"):
                    yield row["prefix"]
        yield from legacy

    checksum_bytes = None
    for base in locations():
        validate_object_key(base, "snapshot prefix")
        manifest_bytes = store.read(f"{base}/manifest.json")
        files_bytes = store.read(f"{base}/files.json")
        if manifest_bytes is None and files_bytes is None:
            checksum_bytes = store.read(f"{base}/manifest.sha256")
            if checksum_bytes is None:
                continue
            break
        document = _json_object(manifest_bytes if manifest_bytes is not None else files_bytes, base)
        recorded = document.get("commit")
        if recorded and recorded not in {sha, sha[:7]}:
            raise CommandError(f"{base} records commit {recorded}, expected {sha}")
        break
    else:
        raise CommandError(f"no snapshot manifest for {sha} under {', '.join(roots)}")
    manifest_records = None
    files_records = None
    if manifest_bytes is not None:
        manifest_records = _records_from_manifest(manifest_bytes, f"{base}/manifest.json")
    if files_bytes is not None:
        files_records = _records_from_files_json(files_bytes, f"{base}/files.json")
    if manifest_records is not None and files_records is not None:
        _cross_check(manifest_records, files_records, base)
    if manifest_records is not None:
        records = manifest_records
        source = "manifest.json"
    elif files_records is not None:
        records = files_records
        source = "files.json"
    else:
        source = "manifest.sha256"
        records = _records_from_checksums(checksum_bytes, f"{base}/{source}")

    def build(staging: Path) -> dict:
        written = []
        if manifest_bytes is not None:
            _place(staging / "manifest.json", manifest_bytes, staging)
            written.append("manifest.json")
        if files_bytes is not None:
            _place(staging / "files.json", files_bytes, staging)
            written.append("files.json")
        if checksum_bytes is not None:
            _place(staging / "manifest.sha256", checksum_bytes, staging)
            written.append("manifest.sha256")
        omitted = []
        for rel, info in records:
            if info.get("uploaded") is False:
                omitted.append(rel)
                continue
            written.append(_write_verified(store, staging, base, rel, None, info))
        meta_key = f"{base}/commit_meta.json"
        meta_raw = store.read(meta_key)
        if meta_raw is None and base.endswith(f"/{sha[:7]}"):
            parent = base.rsplit("/", 1)[0]
            meta_raw = store.read(f"{parent}/{sha}/commit_meta.json")
        if meta_raw is not None and "commit_meta.json" not in written:
            _place(staging / "commit_meta.json", meta_raw, staging)
            written.append("commit_meta.json")
        return {
            "kind": "snapshot",
            "sha": sha,
            "prefix": base,
            "source": source,
            "files": written,
            "not_uploaded": omitted,
        }

    return _publish_tree(out, build)


def list_store(store, settings, sha: str = "") -> dict:
    parts = _list_parts(store, settings.prefixes["parts"], sha)
    snapshots = _list_snapshots(store, settings)
    if sha:
        snapshots = [item for item in snapshots if item["sha"] == sha or item["sha"].startswith(sha)]
    return {"parts": parts, "snapshots": snapshots}


def _pull_slices(store, out: Path, prefix: str, printer: str, slice_id: str) -> list[dict]:
    printer = printer.strip()
    if printer:
        _safe_segment(printer, "printer")
    needle = slice_id.strip().lower()
    keys = [item.key for item in store.list_objects(prefix + "/")]
    metas = []
    for key in keys:
        rel = key[len(prefix) + 1 :]
        parts = rel.split("/")
        unsafe = any(part in {"", ".", ".."} or "\\" in part or part.startswith("/") for part in parts)
        if len(parts) == 4 and parts[1] == "slices" and parts[3] == "meta.json":
            if unsafe:
                raise CommandError(f"refusing path {rel!r}")
            machine = _safe_segment(parts[0], "printer")
            version = _safe_segment(parts[2], "slice")
            if printer and machine != printer:
                continue
            if needle and not version.startswith(needle):
                continue
            metas.append((machine, version, key))
        elif unsafe:
            raise CommandError(f"refusing path {rel!r}")
    if not metas:
        target = printer or "any printer"
        if needle:
            target = f"{target} slice {needle}"
        raise CommandError(f"no slice version for {target} under {prefix}")
    pulled = []
    for machine, version, key in sorted(metas):
        raw = _read(store, key)
        meta = _json_object(raw, key)
        files = _file_map(meta, key)
        slice_out = _contained(out, f"{machine}/slices/{version}")
        names = [_write_verified(store, slice_out, f"{prefix}/{machine}/slices/{version}", "meta.json", raw, None)]
        for rel, info in sorted(files.items()):
            names.append(
                _write_verified(store, slice_out, f"{prefix}/{machine}/slices/{version}", rel, None, info)
            )
        pulled.append({"printer": machine, "slice": version, "files": names})
    return pulled


def _list_parts(store, parts_prefix: str, sha_filter: str) -> list[dict]:
    grouped: dict[tuple[str, str], dict] = {}
    prefix = parts_prefix.strip("/") + "/"
    for item in store.list_objects(prefix):
        rel = item.key[len(prefix) :]
        parts = rel.split("/")
        if len(parts) < 3:
            continue
        sha, name = parts[0], parts[1]
        if sha_filter and not (sha == sha_filter or sha.startswith(sha_filter)):
            continue
        slot = grouped.setdefault((sha, name), {"sha": sha, "name": name, "files": [], "slices": {}})
        if len(parts) >= 5 and parts[3] == "slices":
            file_name = "/".join(parts[5:])
            if file_name:
                slot["slices"].setdefault((parts[2], parts[4]), []).append(file_name)
            continue
        slot["files"].append("/".join(parts[2:]))
    rows = []
    for slot in grouped.values():
        slot["files"] = sorted(set(slot["files"]))
        slot["slices"] = [
            {"printer": machine, "slice": version, "files": sorted(set(names))}
            for (machine, version), names in sorted(slot["slices"].items())
        ]
        rows.append(slot)
    rows.sort(key=lambda item: (item["sha"], item["name"]))
    return rows


def _list_snapshots(store, settings) -> list[dict]:
    found: dict[str, dict] = {}
    roots = _snapshot_roots(settings)
    root = roots[0]
    for candidate in roots:
        prefix = candidate + "/"
        for item in store.list_objects(prefix):
            rel = item.key[len(prefix):]
            sha, _, rest = rel.partition("/")
            if len(sha) not in {7, 40} or any(char not in _HEX for char in sha):
                continue
            slot = found.setdefault(sha, {"sha": sha, "prefix": f"{candidate}/{sha}", "files": []})
            if rest and slot["prefix"] == f"{candidate}/{sha}":
                slot["files"].append(rest)
    history = _read_history(store, settings)
    for row in history:
        sha = str(row.get("sha") or "")
        if not sha:
            continue
        slot = found.setdefault(
            sha,
            {"sha": sha, "prefix": row.get("prefix") or f"{root}/{sha}", "files": []},
        )
        if row.get("subject"):
            slot["subject"] = row["subject"]
        if row.get("track"):
            slot["track"] = row["track"]
    rows = list(found.values())
    for row in rows:
        row["files"] = sorted(set(row.get("files") or []))
    rows.sort(key=lambda item: item["sha"])
    return rows


def _snapshot_roots(settings) -> list[str]:
    from materialize.snapshot.history import snapshot_prefix

    legacy = settings.prefixes["snapshots"].rstrip("/")
    roots = [snapshot_prefix(settings.prefixes["history"], name) for name in _history_repo_names()]
    if legacy != "snapshots":
        return [legacy, *roots]
    return [*roots, legacy]


def _read_history(store, settings) -> list[dict]:
    base = settings.prefixes["history"].rstrip("/")
    validate_object_key(base, "history prefix")
    names = _history_repo_names()
    keys = [f"{base}/{name}/index.json" for name in names if name]
    keys.append(f"{base}/index.json")
    raw = None
    key = keys[-1]
    for candidate in keys:
        raw = store.read(candidate)
        if raw is not None:
            key = candidate
            break
    if raw is None:
        return []
    return _history_rows(store, key, raw)


def _history_repo_names() -> list[str]:
    """History indexes are named for the project, not the directory you ran ls from."""
    from materialize.config import history_repo_names

    names = history_repo_names()
    if names:
        return names
    from materialize.snapshot.gitio import toplevel

    try:
        return [toplevel(Path.cwd()).name]
    except CommandError:
        return []


def _history_rows(store, key: str, raw: bytes) -> list[dict]:
    if raw is None:
        return []
    try:
        document = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    sidecar = store.read(key + ".sha256")
    if sidecar is not None:
        digest = sidecar.decode().strip().split()[0]
        if digest != sha256_bytes(raw):
            raise CommandError(f"{key} does not match its sha256 sidecar")
    rows = document.get("snapshots") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _write_verified(store, out: Path, prefix: str, rel: str, data: bytes | None, info) -> str:
    _safe_rel(rel)
    key = f"{prefix}/{rel}"
    if data is None:
        data = _read(store, key)
    if info is not None:
        _verify(data, info, key)
    destination = _contained(out, rel)
    _place(destination, data, out)
    return rel


def _verify(data: bytes, info: dict, key: str) -> None:
    expect = str(info.get("sha256") or "")
    if len(expect) != 64 or any(char not in _HEX for char in expect):
        raise CommandError(f"{key} is missing a sha256")
    actual = sha256_bytes(data)
    if actual != expect:
        raise CommandError(f"{key} sha256 mismatch: expected {expect}, got {actual}")
    size = info.get("bytes", info.get("size"))
    if size is not None and int(size) != len(data):
        raise CommandError(f"{key} size mismatch: expected {size}, got {len(data)}")


def _place(path: Path, data: bytes, root: Path) -> None:
    try:
        rel = path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError as exc:
        raise CommandError(f"refusing path {path}") from exc
    _contained(root, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    temporary.write_bytes(data)
    temporary.replace(path)


def _pull_marker(out: Path) -> Path:
    """Sibling of the pull directory, so it cannot replace a restored file."""
    return out.parent / f".{out.name}.materialize-pull"


def _tree_manifest(out: Path) -> dict[str, str]:
    """Relative path to sha256 for every file currently under ``out``."""
    files: dict[str, str] = {}
    if not out.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(out):
        dirnames[:] = sorted(name for name in dirnames if name != ".git")
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(out).as_posix()
            files[rel] = sha256_bytes(path.read_bytes())
    return files


def _write_pull_marker(out: Path) -> None:
    """Record the files this pull wrote. A later pull may replace only those bytes."""
    body = {"version": 2, "files": _tree_manifest(out)}
    _pull_marker(out).write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")


def _owns_pull(out: Path) -> bool:
    """True when every file in ``out`` matches the manifest from the last pull.

    A marker that outlives the directory, or a file this pull did not write,
    is not ownership. Missing files are files the pull wrote and the user
    removed, so those do not block a replacement.
    """
    marker = _pull_marker(out)
    if not marker.is_file():
        return False
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    files = recorded.get("files") if isinstance(recorded, dict) else None
    if not isinstance(files, dict):
        return False
    for rel, digest in _tree_manifest(out).items():
        if files.get(rel) != digest:
            return False
    return True


def _publish_tree(out: Path, build) -> dict:
    """Write into a sibling temp dir and move it into place only on success."""
    out = Path(out)
    if out.exists() and not out.is_dir():
        raise CommandError(f"{out} is not a directory")
    _refuse_unsafe_out(out)
    parent = out.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.", dir=parent))
    try:
        result = build(staging)
        _swap_into_place(staging, out)
        _write_pull_marker(out)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    result["out"] = str(out)
    return result


def _contains_git(path: Path) -> bool:
    """A ``.git`` directory or a ``.git`` file (worktree or submodule link)."""
    if path.name == ".git":
        return True
    if not path.is_dir():
        return False
    if (path / ".git").exists():
        return True
    for dirpath, dirnames, filenames in os.walk(path):
        if os.path.basename(dirpath) == ".git" or ".git" in dirnames or ".git" in filenames:
            return True
    return False


def _refuse_unsafe_out(out: Path) -> None:
    """A pull may replace only an empty directory or a directory it wrote before.

    Any ``.git`` directory, including one nested below the top, is refused
    before a file is renamed.
    """
    if not out.exists():
        return
    if _contains_git(out):
        raise CommandError(f"refusing to replace {out}: it contains .git")
    entries = list(out.iterdir())
    if not entries:
        return
    if not _owns_pull(out):
        raise CommandError(
            f"refusing to replace non-empty {out}; it is not a previous pull"
        )


def _swap_into_place(staging: Path, out: Path) -> None:
    _refuse_unsafe_out(out)
    if not out.exists():
        staging.rename(out)
        return
    backup = Path(tempfile.mkdtemp(prefix=f".{out.name}.bak.", dir=out.parent))
    shutil.rmtree(backup)
    out.rename(backup)
    try:
        staging.rename(out)
    except Exception:
        if not out.exists():
            backup.rename(out)
        raise
    _rmtree_no_git(backup)


def _rmtree_no_git(path: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(path):
        if (
            os.path.basename(dirpath) == ".git"
            or ".git" in dirnames
            or ".git" in filenames
        ):
            raise CommandError(f"refusing to delete {dirpath}")
    shutil.rmtree(path)


def _cross_check(manifest: list[tuple[str, dict]], files: list[tuple[str, dict]], base: str) -> None:
    left = _index_records(manifest, f"{base}/manifest.json")
    right = _index_records(files, f"{base}/files.json")
    if set(left) != set(right):
        raise CommandError(f"{base} manifest.json and files.json list different paths")
    for path, (digest, size) in left.items():
        other_digest, other_size = right[path]
        if digest != other_digest or size != other_size:
            raise CommandError(f"{base} manifest.json and files.json disagree on {path}")
    left_uploaded = {path: info.get("uploaded", True) for path, info in manifest}
    right_uploaded = {path: info.get("uploaded", True) for path, info in files}
    if left_uploaded != right_uploaded:
        raise CommandError(f"{base} manifest.json and files.json disagree on uploaded files")


def _index_records(rows: list[tuple[str, dict]], key: str) -> dict[str, tuple[str, int | None]]:
    indexed = {}
    for path, info in rows:
        digest = str(info.get("sha256") or "")
        if len(digest) != 64 or any(char not in _HEX for char in digest):
            raise CommandError(f"{key} entry {path} is missing a sha256")
        size = info.get("bytes", info.get("size"))
        indexed[path] = (digest, None if size is None else int(size))
    return indexed


def _contained(root: Path, rel: str) -> Path:
    base = Path(root).resolve()
    dest = (base / rel).resolve()
    if dest != base and base not in dest.parents:
        raise CommandError(f"refusing path {rel!r}")
    return dest


def _read(store, key: str) -> bytes:
    data = store.read(key)
    if data is None:
        raise CommandError(f"missing object {key}")
    return data


def _json_object(data: bytes, key: str) -> dict:
    try:
        document = json.loads(data.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CommandError(f"{key} is not JSON") from exc
    if not isinstance(document, dict):
        raise CommandError(f"{key} must be a JSON object")
    return document


def _file_map(meta: dict, key: str) -> dict:
    files = meta.get("files") or {}
    if not isinstance(files, dict):
        raise CommandError(f"{key} files must be an object")
    cleaned = {}
    for rel, info in files.items():
        if not isinstance(info, dict):
            raise CommandError(f"{key} entry {rel} must be an object")
        cleaned[str(rel)] = info
    return cleaned


def _records_from_manifest(data: bytes, key: str) -> list[tuple[str, dict]]:
    document = _json_object(data, key)
    rows = document.get("files")
    if not isinstance(rows, list):
        raise CommandError(f"{key} files must be a list")
    records = []
    for row in rows:
        if not isinstance(row, dict) or "path" not in row:
            raise CommandError(f"{key} has a file row without a path")
        records.append((str(row["path"]), row))
    return records


def _records_from_files_json(data: bytes, key: str) -> list[tuple[str, dict]]:
    document = _json_object(data, key)
    rows = document.get("files") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        raise CommandError(f"{key} files must be a list")
    return _records_from_manifest(json.dumps({"files": rows}).encode(), key)


def _records_from_checksums(data: bytes, key: str) -> list[tuple[str, dict]]:
    records = []
    for line in data.decode().splitlines():
        if not line.strip():
            continue
        digest, separator, path = line.partition("  ")
        if not separator:
            digest, separator, path = line.partition(" ")
        if not separator:
            raise CommandError(f"invalid checksum row in {key}")
        records.append((path, {"sha256": digest}))
    return records


def _resolve_sha(store, parts_prefix: str, sha: str, name: str) -> str:
    text = sha.strip().lower()
    if not text or any(char not in _HEX for char in text):
        raise CommandError("sha must be hexadecimal")
    if len(text) == 40:
        return text
    if len(text) < 7:
        raise CommandError("sha must be 40 hex characters or a unique prefix of at least 7")
    found = set()
    legacy = False
    prefix = parts_prefix.strip("/") + "/"
    for item in store.list_objects(prefix):
        segment, _, rel = item.key[len(prefix):].partition("/")
        if rel != f"{name}/meta.json":
            continue
        if len(text) == 7 and segment == text:
            legacy = True
        if segment.startswith(text) and len(segment) == 40 and all(char in _HEX for char in segment):
            found.add(segment)
    if len(found) == 1:
        return next(iter(found))
    if not found:
        if legacy:
            return text
        raise CommandError(f"no published sha starts with {text}")
    raise CommandError(f"sha prefix {text} matches {len(found)} commits")


def _full_sha(sha: str) -> str:
    text = sha.strip().lower()
    if len(text) != 40 or any(char not in _HEX for char in text):
        raise CommandError("snapshot sha must be 40 hex characters")
    return text


def _safe_segment(value: str, label: str) -> str:
    text = value.strip()
    if not text or "/" in text or "\\" in text or text in {".", ".."}:
        raise CommandError(f"invalid {label} {value!r}")
    return text


def _safe_rel(rel: str) -> None:
    if not rel or rel.startswith("/") or "\\" in rel:
        raise CommandError(f"refusing path {rel!r}")
    if any(part in {"", ".", ".."} for part in rel.split("/")):
        raise CommandError(f"refusing path {rel!r}")
