"""Match hole, recess, and pocket perimeters in G-code to the CAD.

A mesh that still contains a hole is not enough. Orca has filled holes when
the slice mesh was unwelded. A perimeter counts only when extruding moves
(E increasing) trace a near-full closed loop on each layer of the hole's
span. Hole coordinates are part coordinates until the arranged bed placement
from the sliced 3MF is applied.
"""

import json
import math
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


# Orca writes leading-dot numbers (E.0213, Z.2). A pattern that requires a
# digit before the dot drops those words and the hole check never sees the move.
_WORD = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)")
_TRANSFORM = re.compile(r"""transform\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_VERTEX = re.compile(
    r"""<vertex\b[^>]*\bx=["']([-+0-9.eE]+)["'][^>]*\by=["']([-+0-9.eE]+)["'][^>]*\bz=["']([-+0-9.eE]+)["']""",
    re.IGNORECASE,
)


def check_holes(
    gcode: str,
    holes: list[dict],
    solids: list[dict] | None = None,
    placement: dict | None = None,
) -> list[dict]:
    moves = parse_moves(gcode)
    findings = []
    for hole in holes:
        if _covered(moves, place_feature(hole, placement)):
            continue
        kind = hole.get("kind", "hole")
        findings.append(
            {
                "check": "hole_perimeter",
                "severity": "error",
                "message": (
                    f"{kind} r={hole['radius']} at ({hole['x']}, {hole['y']}) has no G1/G2/G3 perimeter. "
                    "The slice may have filled it."
                ),
            }
        )
    for solid in solids or []:
        if not _covered(moves, place_feature(solid, placement)):
            continue
        findings.append(
            {
                "check": "missing_solid",
                "severity": "error",
                "message": (
                    f"toolpath cuts a perimeter at ({solid['x']}, {solid['y']}) r={solid['radius']} "
                    "where the CAD is solid"
                ),
            }
        )
    return findings


def parse_moves(gcode: str) -> list[dict]:
    x = y = z = 0.0
    absolute = True
    last_e = 0.0
    relative_e = False
    moves = []
    for raw in gcode.splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        words = {match.group(1).upper(): float(match.group(2)) for match in _WORD.finditer(line)}
        if not words:
            continue
        code = words.get("G")
        mcode = words.get("M")
        if code == 90:
            absolute = True
        elif code == 91:
            absolute = False
        if mcode == 82:
            relative_e = False
        elif mcode == 83:
            relative_e = True
        nx, ny, nz = x, y, z
        if "X" in words:
            nx = words["X"] if absolute else x + words["X"]
        if "Y" in words:
            ny = words["Y"] if absolute else y + words["Y"]
        if "Z" in words:
            nz = words["Z"] if absolute else z + words["Z"]
        extruding = False
        if "E" in words:
            if relative_e:
                extruding = words["E"] > 1e-9
            else:
                extruding = words["E"] > last_e + 1e-9
                last_e = words["E"]
        if code in {2, 3} and extruding:
            center_x = x + words.get("I", 0.0)
            center_y = y + words.get("J", 0.0)
            radius = math.hypot(x - center_x, y - center_y)
            if "R" in words and radius <= 1e-9:
                radius = abs(words["R"])
            end_x = nx if "X" in words or "Y" in words else x
            end_y = ny if "X" in words or "Y" in words else y
            full = math.hypot(end_x - x, end_y - y) <= 0.05 and radius > 1e-6
            start_angle = math.atan2(y - center_y, x - center_x)
            end_angle = math.atan2(end_y - center_y, end_x - center_x)
            sweep = math.tau if full else _directed_sweep(start_angle, end_angle, clockwise=code == 2)
            moves.append(
                {
                    "kind": "arc",
                    "x": center_x,
                    "y": center_y,
                    "z": nz,
                    "radius": radius,
                    "extruding": True,
                    "start_angle": start_angle,
                    "sweep": sweep,
                    "clockwise": code == 2,
                }
            )
        elif code == 1 and extruding:
            moves.append({"kind": "line", "x": nx, "y": ny, "z": nz, "extruding": True})
        if code in {0, 1, 2, 3}:
            x, y, z = nx, ny, nz
    return moves


def parse_arcs(gcode: str) -> list[dict]:
    return [move for move in parse_moves(gcode) if move["kind"] == "arc"]


def _covered(moves, feature) -> bool:
    tolerance = float(feature.get("tolerance", 0.4))
    radius_tol = float(feature.get("radius_tolerance", 0.35))
    cx = float(feature["x"])
    cy = float(feature["y"])
    radius = float(feature["radius"])
    targets, match_tol = _z_targets(feature)
    return all(
        _loop_at(moves, cx, cy, radius, z, match_tol, radius_tol, tolerance) for z in targets
    )


def _z_targets(feature) -> tuple[list[float], float]:
    """Layers the perimeter has to close on. A single z is one layer."""
    if "z0" in feature:
        z0 = float(feature["z0"])
    else:
        z0 = float(feature.get("z", 0.0))
    if "z1" in feature:
        z1 = float(feature["z1"])
    elif "depth" in feature:
        z1 = z0 + float(feature["depth"])
    else:
        z1 = z0
    if z1 < z0:
        z0, z1 = z1, z0
    layer = float(feature.get("layer_height", 0.2))
    if layer <= 0:
        layer = 0.2
    if z1 - z0 <= layer * 1.01:
        match = max(float(feature.get("z_tolerance", layer)), layer)
        return [(z0 + z1) / 2.0], match
    targets = []
    z = z0
    while z < z1 - layer * 0.25:
        targets.append(z)
        z += layer
    targets.append(z1)
    return targets, layer * 0.6


def _loop_at(moves, cx, cy, radius, z, match_tol, radius_tol, center_tol) -> bool:
    angles = []
    for move in moves:
        if not move.get("extruding"):
            continue
        if abs(move["z"] - z) > match_tol:
            continue
        if move["kind"] == "arc":
            if abs(move["x"] - cx) > center_tol or abs(move["y"] - cy) > center_tol:
                continue
            if abs(move["radius"] - radius) > radius_tol:
                continue
            angles.extend(_arc_angles(move))
            continue
        dist = math.hypot(move["x"] - cx, move["y"] - cy)
        if abs(dist - radius) <= radius_tol:
            angles.append(math.atan2(move["y"] - cy, move["x"] - cx))
    return _full_turn(angles)


def _arc_angles(move) -> list[float]:
    sweep = float(move.get("sweep") or 0.0)
    if sweep <= 1e-6:
        return []
    start = float(move["start_angle"])
    clockwise = bool(move.get("clockwise"))
    steps = max(8, int(math.ceil(sweep / math.radians(12))))
    angles = []
    for index in range(steps + 1):
        delta = sweep * index / steps
        angles.append(start - delta if clockwise else start + delta)
    return angles


def _directed_sweep(start: float, end: float, clockwise: bool) -> float:
    if clockwise:
        delta = start - end
    else:
        delta = end - start
    while delta <= 1e-9:
        delta += math.tau
    while delta > math.tau:
        delta -= math.tau
    return delta


def arranged_placement(path: Path) -> dict | None:
    """Bed placement from the arranged plate bbox, else the 3MF transform.

    Orca stores mesh vertices recentered on the part, and records that shift
    as `source_offset` on the normal part. The hole declarations are in the
    part's own coordinates, so the offset uses that restored minimum, not the
    recentered vertex minimum. `Metadata/plate_1.json` `bbox_objects` is the
    arranged box. The P1S gcode is then shifted by `extruder_offset` from the
    gcode header (0 x 2 on this machine, so Y is 2 mm below the plate box).
    Z drops the part's own minimum onto the bed.
    """
    if not zipfile.is_zipfile(path):
        return None
    with zipfile.ZipFile(path) as archive:
        parts = _placed_parts(archive)
        if len(parts) == 1:
            return {"offset": parts[0]["offset"]}
        if len(parts) > 1:
            return {"offset": parts[0]["offset"], "parts": parts}
        offset = _bbox_offset(archive)
        if offset is not None:
            return {"offset": offset}
        matrix = _build_matrix(archive)
    if matrix is None:
        return None
    return {"m": matrix}


def place_feature(feature: dict, placement: dict | None) -> dict:
    """Map a part-coordinate feature through the arranged bed placement."""
    if not placement:
        return feature
    if placement.get("parts"):
        chosen = _containing_part(feature, placement["parts"])
        dx, dy, dz = chosen["offset"]

        def apply(x: float, y: float, z: float) -> tuple[float, float, float]:
            return (x + dx, y + dy, z + dz)

    elif "offset" in placement:
        dx, dy, dz = placement["offset"]

        def apply(x: float, y: float, z: float) -> tuple[float, float, float]:
            return (x + dx, y + dy, z + dz)

    else:
        matrix = placement["m"]

        def apply(x: float, y: float, z: float) -> tuple[float, float, float]:
            return _apply(matrix, x, y, z)

    x = float(feature["x"])
    y = float(feature["y"])
    out = dict(feature)
    if "z" in feature and "z0" not in feature and "z1" not in feature and "depth" not in feature:
        nx, ny, nz = apply(x, y, float(feature["z"]))
        out["x"], out["y"], out["z"] = nx, ny, nz
        return out
    z0 = float(feature["z0"]) if "z0" in feature else float(feature.get("z", 0.0))
    if "z1" in feature:
        z1 = float(feature["z1"])
    elif "depth" in feature:
        z1 = z0 + float(feature["depth"])
    else:
        z1 = z0
    nx, ny, nz0 = apply(x, y, z0)
    _, _, nz1 = apply(x, y, z1)
    out["x"], out["y"] = nx, ny
    out["z0"] = min(nz0, nz1)
    out["z1"] = max(nz0, nz1)
    out.pop("z", None)
    out.pop("depth", None)
    return out


def _containing_part(feature: dict, parts: list[dict]) -> dict:
    """The placed part whose restored box contains this feature, else the first."""
    try:
        x, y = float(feature["x"]), float(feature["y"])
    except (KeyError, TypeError, ValueError):
        return parts[0]
    for part in parts:
        lo, hi = part["min"], part["max"]
        if lo[0] - 0.2 <= x <= hi[0] + 0.2 and lo[1] - 0.2 <= y <= hi[1] + 0.2:
            return part
    return parts[0]


def _placed_parts(archive: zipfile.ZipFile) -> list[dict]:
    """One bed offset per normal part, paired with plate boxes in order."""
    boxes = _plate_bboxes(archive)
    sources = _source_offsets(archive)
    if not boxes or not sources:
        return []
    extruder_x, extruder_y = _extruder_offset(archive)
    placed = []
    for index, (part_id, shift) in enumerate(sources):
        bounds = _object_bounds(archive, part_id)
        if bounds is None:
            continue
        stored_min, stored_max = bounds
        part_min = tuple(stored_min[axis] + shift[axis] for axis in range(3))
        part_max = tuple(stored_max[axis] + shift[axis] for axis in range(3))
        plate = boxes[index] if index < len(boxes) else boxes[0]
        placed.append(
            {
                "offset": (
                    plate[0] - part_min[0] - extruder_x,
                    plate[1] - part_min[1] - extruder_y,
                    -part_min[2],
                ),
                "min": part_min,
                "max": part_max,
            }
        )
    return placed


def _plate_bboxes(archive: zipfile.ZipFile) -> list[tuple[float, float, float, float]]:
    name = "Metadata/plate_1.json"
    if name not in archive.namelist():
        return []
    try:
        data = json.loads(archive.read(name).decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return []
    boxes = data.get("bbox_objects") if isinstance(data, dict) else None
    if not isinstance(boxes, list):
        return []
    found = []
    for box in boxes:
        if not isinstance(box, dict):
            continue
        bbox = box.get("bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            continue
        try:
            found.append(tuple(float(value) for value in bbox[:4]))
        except (TypeError, ValueError):
            continue
    return found


def _object_bounds(
    archive: zipfile.ZipFile, object_id: str
) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
    pattern = re.compile(
        rf'<object\b[^>]*\bid="{re.escape(object_id)}"[^>]*>(.*?)</object>',
        re.IGNORECASE | re.DOTALL,
    )
    for name in archive.namelist():
        if not name.lower().endswith(".model"):
            continue
        text = archive.read(name).decode("utf-8", "replace")
        match = pattern.search(text)
        if match is None:
            continue
        lows = [math.inf, math.inf, math.inf]
        highs = [-math.inf, -math.inf, -math.inf]
        found = False
        for vertex in _VERTEX.finditer(match.group(1)):
            found = True
            coords = [float(vertex.group(index)) for index in range(1, 4)]
            for index, value in enumerate(coords):
                lows[index] = min(lows[index], value)
                highs[index] = max(highs[index], value)
        if found:
            return (tuple(lows), tuple(highs))
    return None


def _bbox_offset(archive: zipfile.ZipFile) -> tuple[float, float, float] | None:
    plate = _plate_bbox(archive)
    part_min = _part_min(archive)
    if plate is None or part_min is None:
        return None
    extruder_x, extruder_y = _extruder_offset(archive)
    return (
        plate[0] - part_min[0] - extruder_x,
        plate[1] - part_min[1] - extruder_y,
        -part_min[2],
    )


def _part_min(archive: zipfile.ZipFile) -> tuple[float, float, float] | None:
    """Original part minimum.

    Orca recenters the stored mesh and writes the shift it removed into
    `source_offset_*`. Adding that shift back is the part's own minimum.
    A file without that metadata is already in part coordinates.
    """
    for part_id, offset in _source_offsets(archive):
        stored = _object_min(archive, part_id)
        if stored is None:
            continue
        return (stored[0] + offset[0], stored[1] + offset[1], stored[2] + offset[2])
    return _mesh_bbox(archive)


def _source_offsets(archive: zipfile.ZipFile) -> list[tuple[str, tuple[float, float, float]]]:
    name = "Metadata/model_settings.config"
    if name not in archive.namelist():
        return []
    try:
        root = ET.fromstring(archive.read(name))
    except ET.ParseError:
        return []
    found = []
    for part in root.iter("part"):
        if part.get("subtype") != "normal_part":
            continue
        meta = {item.get("key"): item.get("value") for item in part.findall("metadata")}
        try:
            offset = (
                float(meta["source_offset_x"]),
                float(meta["source_offset_y"]),
                float(meta["source_offset_z"]),
            )
        except (KeyError, TypeError, ValueError):
            continue
        part_id = part.get("id")
        if part_id:
            found.append((part_id, offset))
    return found


def _object_min(archive: zipfile.ZipFile, object_id: str) -> tuple[float, float, float] | None:
    ns = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
    for name in archive.namelist():
        if not name.lower().endswith(".model"):
            continue
        try:
            root = ET.fromstring(archive.read(name))
        except ET.ParseError:
            continue
        for obj in root.iter(f"{ns}object"):
            if obj.get("id") != object_id:
                continue
            mins = [math.inf, math.inf, math.inf]
            found = False
            for vertex in obj.iter(f"{ns}vertex"):
                try:
                    coords = (float(vertex.get("x")), float(vertex.get("y")), float(vertex.get("z")))
                except (TypeError, ValueError):
                    continue
                found = True
                for index, value in enumerate(coords):
                    mins[index] = min(mins[index], value)
            if found:
                return (mins[0], mins[1], mins[2])
    return None


def _extruder_offset(archive: zipfile.ZipFile) -> tuple[float, float]:
    """First `extruder_offset` pair from the gcode header. `0x2` is X=0, Y=2."""
    names = [name for name in archive.namelist() if name.lower().endswith(".gcode")]
    names.sort()
    for name in names:
        text = archive.read(name).decode("utf-8", "replace")
        for line in text.splitlines():
            if not line.lower().startswith("; extruder_offset"):
                continue
            raw = line.split("=", 1)[-1].strip().split(",")[0].strip()
            if "x" not in raw.lower():
                continue
            left, right = re.split(r"[xX]", raw, maxsplit=1)
            try:
                return (float(left), float(right))
            except ValueError:
                continue
    return (0.0, 0.0)


def _plate_bbox(archive: zipfile.ZipFile) -> tuple[float, float, float, float] | None:
    name = "Metadata/plate_1.json"
    if name not in archive.namelist():
        return None
    try:
        data = json.loads(archive.read(name).decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None
    boxes = data.get("bbox_objects") if isinstance(data, dict) else None
    if not isinstance(boxes, list):
        return None
    for box in boxes:
        if not isinstance(box, dict):
            continue
        bbox = box.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            try:
                return tuple(float(value) for value in bbox[:4])
            except (TypeError, ValueError):
                continue
    return None


def _mesh_bbox(archive: zipfile.ZipFile) -> tuple[float, float, float] | None:
    mins = [math.inf, math.inf, math.inf]
    found = False
    for name in archive.namelist():
        if not name.lower().endswith(".model"):
            continue
        text = archive.read(name).decode("utf-8", "replace")
        for match in _VERTEX.finditer(text):
            found = True
            for index in range(3):
                mins[index] = min(mins[index], float(match.group(index + 1)))
    if not found:
        return None
    return (mins[0], mins[1], mins[2])


def _build_matrix(archive: zipfile.ZipFile) -> list[float] | None:
    found: list[list[float]] = []
    for name in archive.namelist():
        if not name.lower().endswith((".model", ".xml", ".config")):
            continue
        text = archive.read(name).decode("utf-8", "replace")
        for match in _TRANSFORM.finditer(text):
            parts = match.group(1).split()
            if len(parts) != 12:
                continue
            try:
                found.append([float(item) for item in parts])
            except ValueError:
                continue
    if not found:
        return None
    for matrix in found:
        if any(abs(value) > 1e-6 for value in matrix[9:12]):
            return matrix
    return found[0]


def _apply(matrix, x: float, y: float, z: float) -> tuple[float, float, float]:
    m1, m2, m3, m4, m5, m6, m7, m8, m9, m10, m11, m12 = matrix
    return (
        m1 * x + m2 * y + m3 * z + m10,
        m4 * x + m5 * y + m6 * z + m11,
        m7 * x + m8 * y + m9 * z + m12,
    )


def _full_turn(angles: list[float]) -> bool:
    ordered = sorted(set(round(angle, 3) for angle in angles))
    if len(ordered) < 8:
        return False
    gaps = [ordered[index + 1] - ordered[index] for index in range(len(ordered) - 1)]
    gaps.append(ordered[0] + 2 * math.pi - ordered[-1])
    return max(gaps) <= math.radians(50)
