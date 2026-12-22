"""Turn a parametric part module into STEP, STL, 3MF, GLB, and a preview.

A module with `make_assembly` is exported as an assembly instead: one mesh
per child, plus view.json describing placements. A module with `make_part`
also writes model.glb and view.json next to the slice inputs.
"""

import importlib.util
import re
import subprocess
from dataclasses import replace
from pathlib import Path

from materialize import jobs
from materialize.assembly import FILAMENT, export_assembly, part_view
from materialize.errors import CommandError
from materialize.glb import atomic_write, dump_json, parse_color, write_glb
from materialize.mesh import write_3mf, write_preview
from materialize.print_spec import PRINT_JSON, normalize_spec, write_print_json


def _record_verify(module, params: dict, out: Path) -> None:
    from materialize.verify.run import verify_module

    report = verify_module(module, params)
    if not report["features"]:
        return
    atomic_write(out / "verify.json", dump_json(report))
    if report["ok"]:
        return
    reasons = []
    for feature in report["features"]:
        reasons.extend(feature["reasons"])
    raise CommandError("functional verification failed: " + "; ".join(reasons))


def parse_sets(pairs: list[str]) -> dict:
    params = {}
    for pair in pairs:
        if "=" not in pair:
            raise CommandError(f"--set expects name=value, got {pair}")
        name, raw = pair.split("=", 1)
        params[name.strip()] = _coerce(raw.strip())
    return params


def build(module_path: Path, out: Path, params: dict) -> dict:
    module_path = Path(module_path).resolve()
    module = load_module(module_path)
    name = getattr(module, "PART_NAME", module_path.stem)
    out = Path(out)
    if hasattr(module, "make_assembly"):
        try:
            assembly = module.make_assembly(**params)
        except TypeError as exc:
            raise CommandError(f"make_assembly rejected params: {exc}") from exc
        manifest = export_assembly(out, name, assembly, params)
        job = jobs.create(out, name=name, module=str(module_path), params=params)
        _record_build(out, module_path)
        _record_check(module_path, params, out)
        job = jobs.load(out)
        return {
            "job": str(out),
            "name": name,
            "status": job["status"],
            "kind": "assembly",
            "parts": [part["id"] for part in manifest["parts"]],
        }
    if not hasattr(module, "make_part"):
        raise CommandError(f"{module_path} must define make_part or make_assembly")
    try:
        part = module.make_part(**params)
    except TypeError as exc:
        raise CommandError(f"make_part rejected params: {exc}") from exc
    volume = float(part.volume)
    if volume <= 0:
        raise CommandError(f"{name} has no volume")
    out.mkdir(parents=True, exist_ok=True)
    _record_verify(module, params, out)
    from build123d import export_step, export_stl

    step_path = out / "model.step"
    if not export_step(part, step_path):
        raise CommandError("STEP export failed")
    normalize_step(step_path)
    if not export_stl(part, out / "model.stl", tolerance=0.1, angular_tolerance=0.1):
        raise CommandError("STL export failed")
    vertices, triangles = part.tessellate(0.1)
    if not triangles:
        raise CommandError("tessellation produced no triangles")
    from materialize.qa.mesh import prepare_print_mesh

    vertices, triangles = prepare_print_mesh(vertices, triangles)
    write_3mf(out / "model.3mf", vertices, triangles)
    write_preview(out / "preview.png", vertices, triangles)
    color = parse_color(getattr(module, "PART_COLOR", None) or FILAMENT)
    write_glb(out / "model.glb", vertices, triangles, color, name)
    atomic_write(out / "view.json", dump_json(part_view(name, color, params)))
    bosses = _write_print_spec(module, out, params, vertices)
    job = jobs.create(
        out,
        name=name,
        module=str(module_path),
        params=params,
    )
    _record_build(out, module_path)
    _record_check(module_path, params, out)
    job = jobs.load(out)
    return {
        "job": str(out),
        "name": name,
        "status": job["status"],
        "kind": "part",
        "volume_mm3": round(volume, 3),
        "triangles": len(triangles),
        "mesh": "model.glb",
        "bosses": bosses,
    }


def _record_build(job_dir: Path, module_path: Path) -> None:
    """Bind the job to the module bytes, and to the commit when those bytes are in HEAD."""
    from materialize.meta import sha256_file
    from materialize.publish import _commit_sha, checkout_of

    job = jobs.load(job_dir)
    job["module_sha256"] = sha256_file(module_path)
    repo = checkout_of(module_path)
    if repo is not None and _module_matches_head(repo, module_path):
        try:
            job["build_commit"] = _commit_sha(repo)
        except CommandError:
            pass
    jobs.save(job_dir, job)


def _module_matches_head(repo: Path, module_path: Path) -> bool:
    """True when git hash-object of the module equals HEAD:<path>."""
    try:
        rel = module_path.resolve().relative_to(repo.resolve()).as_posix()
        head = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"HEAD:{rel}"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        working = subprocess.check_output(
            ["git", "-C", str(repo), "hash-object", str(module_path)],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError, OSError):
        return False
    return bool(head) and head == working


def _record_check(module_path: Path, params: dict, out: Path) -> None:
    """Approval reads this record. A failing check stops the build."""
    from materialize.qa.run import store_check

    recorded = store_check(module_path, params, out)
    job = jobs.load(out)
    job["check"] = recorded
    jobs.save(out, job)
    if recorded["ok"]:
        return
    messages = [
        item.get("message", "")
        for item in recorded["findings"]
        if item.get("severity") == "error"
    ]
    detail = "; ".join(message for message in messages if message)
    raise CommandError(f"check failed: {detail or 'see the check findings'}")


def _write_print_spec(module, out: Path, params: dict, vertices) -> int:
    path = out / PRINT_JSON
    if not hasattr(module, "print_spec"):
        if path.exists():
            path.unlink()
        return 0
    try:
        raw = module.print_spec(**params)
    except TypeError as exc:
        raise CommandError(f"print_spec rejected params: {exc}") from exc
    spec = normalize_spec(raw)
    mins, maxs = _bbox(vertices)
    write_print_json(path, replace(spec, bbox_min=mins, bbox_max=maxs))
    return len(spec.bosses)


def _bbox(vertices) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    points = []
    for vertex in vertices:
        if hasattr(vertex, "X"):
            points.append((float(vertex.X), float(vertex.Y), float(vertex.Z)))
        else:
            points.append((float(vertex[0]), float(vertex[1]), float(vertex[2])))
    if not points:
        raise CommandError("tessellation produced no vertices")
    mins = tuple(min(point[index] for point in points) for index in range(3))
    maxs = tuple(max(point[index] for point in points) for index in range(3))
    return mins, maxs


def load_module(module_path: Path):
    spec = importlib.util.spec_from_file_location("materialize_part", module_path)
    if spec is None or spec.loader is None:
        raise CommandError(f"cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_part(module_path: Path, params: dict):
    module = load_module(module_path)
    if not hasattr(module, "make_part"):
        raise CommandError(f"{module_path} must define make_part")
    try:
        part = module.make_part(**params)
    except TypeError as exc:
        raise CommandError(f"make_part rejected params: {exc}") from exc
    name = getattr(module, "PART_NAME", module_path.stem)
    return name, part


_STEP_TIME = re.compile(
    r"(FILE_NAME\s*\(\s*'[^']*'\s*,\s*)'\d{4}-\d{2}-\d{2}T[^']*'",
    re.IGNORECASE,
)


def normalize_step_bytes(data: bytes) -> bytes:
    """Replace the FILE_NAME timestamp so an identical solid exports identical bytes."""
    text = data.decode("latin-1")
    end = text.upper().find("ENDSEC;")
    head, tail = (text[:end], text[end:]) if end != -1 else (text, "")
    head, _count = _STEP_TIME.subn(r"\1'1970-01-01T00:00:00'", head, count=1)
    return (head + tail).encode("latin-1")


def normalize_step(path: Path) -> None:
    path = Path(path)
    path.write_bytes(normalize_step_bytes(path.read_bytes()))


def _coerce(raw: str):
    try:
        if any(ch in raw for ch in ".eE"):
            return float(raw)
        return int(raw)
    except ValueError:
        return raw
