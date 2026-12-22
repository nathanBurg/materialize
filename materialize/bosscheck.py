"""Check that sliced gcode keeps declared insert bosses solid.

Reads gcode from a `.gcode` file or from `Metadata/plate_1.gcode` inside a
3MF. Orca tags extrusions with `;TYPE:` or `; FEATURE:`. A boss passes when
the interior of its solid cylinder contains solid infill or perimeters and
no sparse infill.

The cylinder is the one from `print_spec.solid_cylinder`, inset by one
default line width (0.45 mm) so a line that only clips the modifier boundary
is not the thing under test. Bed placement comes from `Metadata/plate_1.json`
`bbox_objects` when that file is in the 3MF, and otherwise from
`EXCLUDE_OBJECT_DEFINE CENTER=`. Z is shifted so the part sits on the bed.
"""

import json
import math
import re
import zipfile
from pathlib import Path

from materialize.errors import CommandError
from materialize.print_spec import PrintSpec, SolidCylinder, load_print_json, solid_cylinder

CHECK_INSET_MM = 0.45
_SAMPLE_MM = 0.25
# Unretracts (`G1 E…` with no XY move) sit on the previous feature tag.
# They are not infill. A real extrusion moves in XY.
_MIN_EXTRUDE_MM = 0.05
_TYPE_RE = re.compile(r"^\s*;\s*(?:TYPE|FEATURE)\s*:\s*(.*?)\s*$", re.IGNORECASE)
_CENTER_RE = re.compile(
    r"EXCLUDE_OBJECT_DEFINE\b.*?CENTER\s*=\s*([-+0-9.eE]+)\s*,\s*([-+0-9.eE]+)",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)")
PLATE_MEMBER = "Metadata/plate_1.gcode"


def read_gcode(path: Path) -> str:
    path = Path(path)
    if not path.is_file():
        raise CommandError(f"gcode not found: {path}")
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            names = [name for name in archive.namelist() if name.lower().endswith(".gcode") and not name.endswith("/")]
            if PLATE_MEMBER in names:
                chosen = PLATE_MEMBER
            elif len(names) == 1:
                chosen = names[0]
            else:
                found = ", ".join(names) if names else "none"
                raise CommandError(f"{path} needs Metadata/plate_1.gcode. Found {found}.")
            return archive.read(chosen).decode("utf-8", "replace")
    return path.read_text(encoding="utf-8", errors="replace")


def verify_job(job_dir: Path, gcode: Path | None = None, spec_path: Path | None = None) -> dict:
    job_dir = Path(job_dir)
    spec = load_print_json(spec_path or (job_dir / "print.json"))
    if spec is None:
        raise CommandError(f"no print.json in {job_dir}")
    path = gcode or (job_dir / "job.gcode.3mf")
    text = read_gcode(path)
    placement = _plate_bbox_offset(path, spec) if zipfile.is_zipfile(path) else None
    return verify_gcode(text, spec, source=str(path), placement=placement)


def verify_gcode(text: str, spec: PrintSpec, source: str = "", placement: tuple[float, float, float] | None = None) -> dict:
    if spec.bbox_min is None or spec.bbox_max is None:
        raise CommandError("print.json bbox is required to map boss coordinates onto the gcode")
    offset = placement if placement is not None else _placement(text, spec.bbox_min, spec.bbox_max)
    bosses = []
    passed = True
    for boss in spec.bosses:
        region = solid_cylinder(boss)
        # Inset the ends as well as the radius. A line that only clips the
        # modifier boundary is outside the region under test.
        placed = SolidCylinder(
            name=region.name,
            start=(
                region.start[0] + offset[0] + region.axis[0] * CHECK_INSET_MM,
                region.start[1] + offset[1] + region.axis[1] * CHECK_INSET_MM,
                region.start[2] + offset[2] + region.axis[2] * CHECK_INSET_MM,
            ),
            axis=region.axis,
            length=region.length - 2.0 * CHECK_INSET_MM,
            radius=region.radius - CHECK_INSET_MM,
        )
        if placed.radius <= 0 or placed.length <= 0:
            bosses.append(
                {
                    "name": boss.name,
                    "pass": False,
                    "reason": "solid region is smaller than the 0.45 mm check inset",
                    "sparse": 0,
                    "solid": 0,
                    "other": 0,
                }
            )
            passed = False
            continue
        counts = _count_extrusions(text, placed)
        ok = counts["sparse"] == 0 and counts["other"] == 0 and counts["solid"] > 0
        reason = "solid infill and perimeters only"
        if counts["sparse"]:
            reason = "sparse infill inside the boss region"
        elif counts["other"]:
            reason = "extrusion inside the boss region is not solid infill or a perimeter"
        elif counts["solid"] == 0:
            reason = "no solid infill or perimeter inside the boss region"
        bosses.append(
            {
                "name": boss.name,
                "pass": ok,
                "reason": reason,
                "sparse": counts["sparse"],
                "solid": counts["solid"],
                "other": counts["other"],
            }
        )
        passed = passed and ok
    return {
        "passed": passed,
        "source": source,
        "inset_mm": CHECK_INSET_MM,
        "placement_mm": [offset[0], offset[1], offset[2]],
        "bosses": bosses,
    }


def _plate_bbox_offset(path: Path, spec: PrintSpec):
    """Map part coordinates onto the bed using Orca's plate_1.json object bbox."""
    try:
        with zipfile.ZipFile(path) as archive:
            if "Metadata/plate_1.json" not in archive.namelist():
                return None
            data = json.loads(archive.read("Metadata/plate_1.json").decode("utf-8", "replace"))
    except (OSError, zipfile.BadZipFile, json.JSONDecodeError):
        return None
    boxes = data.get("bbox_objects") or []
    if not boxes or spec.bbox_min is None or spec.bbox_max is None:
        return None
    width = spec.bbox_max[0] - spec.bbox_min[0]
    depth = spec.bbox_max[1] - spec.bbox_min[1]
    chosen = None
    for item in boxes:
        bbox = item.get("bbox") if isinstance(item, dict) else None
        if not bbox or len(bbox) < 4:
            continue
        if abs((float(bbox[2]) - float(bbox[0])) - width) <= 1.0 and abs((float(bbox[3]) - float(bbox[1])) - depth) <= 1.0:
            chosen = bbox
            break
    if chosen is None and len(boxes) == 1 and boxes[0].get("bbox"):
        chosen = boxes[0]["bbox"]
    if chosen is None:
        return None
    return (float(chosen[0]) - spec.bbox_min[0], float(chosen[1]) - spec.bbox_min[1], -spec.bbox_min[2])


def _placement(text: str, bbox_min, bbox_max) -> tuple[float, float, float]:
    center_x = (bbox_min[0] + bbox_max[0]) / 2.0
    center_y = (bbox_min[1] + bbox_max[1]) / 2.0
    match = _CENTER_RE.search(text)
    dx = float(match.group(1)) - center_x if match else 0.0
    dy = float(match.group(2)) - center_y if match else 0.0
    # Orca drops the mesh onto the bed. A part modeled with min Z at 0 does not move.
    dz = -bbox_min[2]
    return (dx, dy, dz)


def _count_extrusions(text: str, region: SolidCylinder) -> dict[str, int]:
    absolute_xyz = True
    absolute_e = True
    pos = [0.0, 0.0, 0.0]
    e_pos = 0.0
    motion = 1
    feature = ""
    counts = {"sparse": 0, "solid": 0, "other": 0}
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        typed = _TYPE_RE.match(stripped)
        if typed:
            feature = typed.group(1)
            continue
        if stripped.startswith(";"):
            continue
        words = {word.upper(): float(value) for word, value in _WORD_RE.findall(stripped)}
        is_motion = False
        if "G" in words:
            code = int(words["G"])
            if code == 92:
                for index, axis in enumerate("XYZ"):
                    if axis in words:
                        pos[index] = words[axis]
                if "E" in words:
                    e_pos = words["E"]
                continue
            if code in {0, 1, 2, 3}:
                motion = code
                is_motion = True
            elif code == 90:
                absolute_xyz = True
            elif code == 91:
                absolute_xyz = False
        if "M" in words:
            code = int(words["M"])
            if code == 82:
                absolute_e = True
            elif code == 83:
                absolute_e = False
        # M201 and the rest carry X/Y/Z/E as parameters, not as a toolpath.
        if not is_motion:
            continue
        if not any(axis in words for axis in ("X", "Y", "Z", "E", "I", "J")):
            continue
        end = pos[:]
        for index, axis in enumerate("XYZ"):
            if axis not in words:
                continue
            end[index] = words[axis] if absolute_xyz else pos[index] + words[axis]
        extruding = False
        if "E" in words:
            if absolute_e:
                extruding = words["E"] > e_pos + 1e-6
                e_pos = words["E"]
            else:
                extruding = words["E"] > 1e-6
        start = tuple(pos)
        finish = tuple(end)
        if extruding and motion != 0 and _horizontal_length(start, finish, motion, words) >= _MIN_EXTRUDE_MM:
            kind = _classify(feature)
            points = _path(start, finish, motion, words)
            if any(_inside(point, region) for point in points):
                counts[kind] += 1
        pos = end
    return counts


def _horizontal_length(start, finish, motion: int, words: dict) -> float:
    if motion in {2, 3} and ("I" in words or "J" in words):
        points = _path(start, finish, motion, words)
        return sum(
            math.hypot(points[index + 1][0] - points[index][0], points[index + 1][1] - points[index][1])
            for index in range(len(points) - 1)
        )
    return math.hypot(finish[0] - start[0], finish[1] - start[1])


def _path(start, finish, motion: int, words: dict) -> list[tuple[float, float, float]]:
    if motion in {2, 3} and ("I" in words or "J" in words):
        return _arc(start, finish, words.get("I", 0.0), words.get("J", 0.0), clockwise=motion == 2)
    return _samples(start, finish)


def _samples(start, finish) -> list[tuple[float, float, float]]:
    length = math.dist(start, finish)
    steps = max(1, int(math.ceil(length / _SAMPLE_MM)))
    points = []
    for step in range(steps + 1):
        t = step / steps
        points.append(tuple(start[i] + (finish[i] - start[i]) * t for i in range(3)))
    return points


def _arc(start, finish, i_off: float, j_off: float, clockwise: bool) -> list[tuple[float, float, float]]:
    cx = start[0] + i_off
    cy = start[1] + j_off
    radius = math.hypot(start[0] - cx, start[1] - cy)
    if radius < 1e-9:
        return _samples(start, finish)
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    a1 = math.atan2(finish[1] - cy, finish[0] - cx)
    if clockwise:
        if a1 >= a0:
            a1 -= 2.0 * math.pi
    elif a1 <= a0:
        a1 += 2.0 * math.pi
    sweep = a1 - a0
    length = abs(sweep) * radius
    steps = max(1, int(math.ceil(length / _SAMPLE_MM)))
    points = []
    for step in range(steps + 1):
        t = step / steps
        angle = a0 + sweep * t
        points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle), start[2] + (finish[2] - start[2]) * t))
    return points


def _classify(feature: str) -> str:
    text = feature.strip().lower()
    if "sparse" in text or text in {"internal infill", "infill"}:
        return "sparse"
    if any(
        token in text
        for token in ("solid", "top surface", "bottom surface", "wall", "perimeter", "gap infill", "overhang", "bridge")
    ):
        return "solid"
    return "other"


def _inside(point, region: SolidCylinder) -> bool:
    delta = (
        point[0] - region.start[0],
        point[1] - region.start[1],
        point[2] - region.start[2],
    )
    along = delta[0] * region.axis[0] + delta[1] * region.axis[1] + delta[2] * region.axis[2]
    if along < -1e-6 or along > region.length + 1e-6:
        return False
    radial_sq = 0.0
    for index in range(3):
        off = delta[index] - region.axis[index] * along
        radial_sq += off * off
    return radial_sq <= region.radius * region.radius + 1e-6
