"""Export a build123d assembly as one GLB per part plus view.json.

`make_assembly` returns a Compound whose children are the parts. Each child
keeps its label, color, and location. Nested children are flattened with
their world placement. Meshes are written in the part's local frame, and
`transform` in view.json is that placement in glTF's Y-up millimeters.
"""

from pathlib import Path

from materialize.errors import CommandError
from materialize.glb import IDENTITY, atomic_write, cad_matrix_to_gltf, dump_json, parse_color, write_glb
from materialize.meta import git_sha

FILAMENT = "#e08a3c"


def export_assembly(out: Path, name: str, assembly, params: dict) -> dict:
    leaves = list(_leaves(assembly))
    if not leaves:
        raise CommandError("make_assembly must return a build123d assembly with children")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    from build123d import Location, export_step, export_stl

    from materialize.build import normalize_step

    used: set[str] = set()
    parts = []
    for index, shape in enumerate(leaves):
        label = (getattr(shape, "label", "") or "").strip() or f"part_{index + 1}"
        part_id = _unique(_slug(label), used)
        color = _color_of(shape, index)
        local = shape.located(Location())
        # located() keeps the assembly parent, and the STEP writer rejects that copy.
        local.parent = None
        if float(local.volume) <= 0:
            raise CommandError(f"{label} has no volume")
        part_dir = out / part_id
        part_dir.mkdir(parents=True, exist_ok=True)
        step_path = part_dir / "model.step"
        if not export_step(local, step_path):
            raise CommandError(f"STEP export failed for {label}")
        normalize_step(step_path)
        if not export_stl(local, part_dir / "model.stl", tolerance=0.1, angular_tolerance=0.1):
            raise CommandError(f"STL export failed for {label}")
        vertices, triangles = local.tessellate(0.1)
        if not triangles:
            raise CommandError(f"{label} tessellation produced no triangles")
        write_glb(part_dir / "model.glb", vertices, triangles, color, label)
        parts.append(
            {
                "id": part_id,
                "name": label,
                "mesh": f"{part_id}/model.glb",
                "color": [round(float(channel), 6) for channel in color],
                "transform": _transform(shape),
            }
        )
    manifest = view_document("assembly", name, parts, params)
    atomic_write(out / "view.json", dump_json(manifest))
    return manifest


def part_view(name: str, color, params: dict | None) -> dict:
    rgba = parse_color(color)
    return view_document(
        "part",
        name,
        [
            {
                "id": _slug(name),
                "name": name,
                "mesh": "model.glb",
                "color": [round(float(channel), 6) for channel in rgba],
                "transform": list(IDENTITY),
            }
        ],
        params,
    )


def view_document(kind: str, name: str, parts: list, params: dict | None) -> dict:
    return {
        "format": 1,
        "kind": kind,
        "name": name,
        "git_sha": git_sha(),
        "params": params or {},
        "units": "millimeter",
        "up": "Y",
        "parts": parts,
    }


def location_matrix(location) -> list[float]:
    """Column-major 4x4 of a build123d Location, still in the CAD frame."""
    trsf = location.wrapped.Transformation()
    matrix = [0.0] * 16
    for row in range(3):
        for col in range(3):
            matrix[col * 4 + row] = float(trsf.Value(row + 1, col + 1))
    translation = trsf.TranslationPart()
    matrix[12] = float(translation.X())
    matrix[13] = float(translation.Y())
    matrix[14] = float(translation.Z())
    matrix[15] = 1.0
    return matrix


def _transform(shape) -> list[float]:
    if getattr(shape, "parent", None) is not None:
        location = shape.global_location
    else:
        location = shape.location
    return cad_matrix_to_gltf(location_matrix(location))


def _leaves(node):
    children = list(getattr(node, "children", None) or [])
    if children:
        for child in children:
            yield from _leaves(child)
        return
    yield node


def _color_of(shape, index: int):
    color = getattr(shape, "color", None)
    if color is None:
        return parse_color(FILAMENT if index == 0 else _FALLBACK[index % len(_FALLBACK)])
    channels = [float(channel) for channel in color]
    if len(channels) == 3:
        channels.append(1.0)
    return tuple(channels[:4])


_FALLBACK = ("#1e1e22", "#254066", "#c8c4bc", "#6b8f71", "#8c463c")


def _slug(value: str) -> str:
    cleaned = []
    for ch in value.lower():
        if ch.isalnum() or ch == "_":
            cleaned.append(ch)
        elif cleaned and cleaned[-1] not in "-_":
            cleaned.append("-")
    return "".join(cleaned).strip("-_") or "part"


def _unique(base: str, used: set[str]) -> str:
    name = base
    number = 2
    while name in used:
        name = f"{base}-{number}"
        number += 1
    used.add(name)
    return name
