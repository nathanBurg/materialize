"""Per-part slice settings and heat-set insert bosses.

A part module may define `print_spec(**params) -> PrintSpec`. `build` writes
`print.json` next to the mesh. `slice` reads that file.

Boss cylinders are the insert cavity, not the plastic around it. `center` is
the point where the insert enters. `axis` points into the part. `diameter`
and `depth` are the cavity. `margin` is extra plastic that must slice solid:
the radius grows by `margin`, and the cylinder extends by `margin` past both
ends. The slicer turns that cylinder into an Orca modifier with 100% infill.
"""

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from materialize.errors import CommandError

PRINT_JSON = "print.json"
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class InsertBoss:
    name: str
    center: tuple[float, float, float]
    axis: tuple[float, float, float]
    diameter: float
    depth: float
    margin: float

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "center": [self.center[0], self.center[1], self.center[2]],
            "axis": [self.axis[0], self.axis[1], self.axis[2]],
            "diameter": self.diameter,
            "depth": self.depth,
            "margin": self.margin,
        }


@dataclass(frozen=True)
class SolidCylinder:
    """Finite cylinder in part coordinates, before the slicer moves the part."""

    name: str
    start: tuple[float, float, float]
    axis: tuple[float, float, float]
    length: float
    radius: float


@dataclass(frozen=True)
class PrintSpec:
    process: str | None = None
    filament: str | None = None
    overrides: dict[str, str] = field(default_factory=dict)
    bosses: tuple[InsertBoss, ...] = ()
    bbox_min: tuple[float, float, float] | None = None
    bbox_max: tuple[float, float, float] | None = None

    def to_json(self) -> dict:
        body = {
            "version": 1,
            "process": self.process,
            "filament": self.filament,
            "overrides": dict(self.overrides),
            "bosses": [boss.to_json() for boss in self.bosses],
        }
        if self.bbox_min is not None and self.bbox_max is not None:
            body["bbox"] = {"min": list(self.bbox_min), "max": list(self.bbox_max)}
        return body


def normalize_spec(spec: PrintSpec) -> PrintSpec:
    if not isinstance(spec, PrintSpec):
        raise CommandError("print_spec must return a PrintSpec")
    process = spec.process.strip() if isinstance(spec.process, str) and spec.process.strip() else None
    filament = spec.filament.strip() if isinstance(spec.filament, str) and spec.filament.strip() else None
    overrides = {}
    for key, value in spec.overrides.items():
        if not isinstance(key, str) or not _KEY.match(key):
            raise CommandError(f"process override key {key!r} is not an Orca setting name")
        text = str(value)
        if "\n" in text or "\r" in text:
            raise CommandError(f"process override {key} cannot contain a newline")
        overrides[key] = text
    seen = set()
    bosses = []
    for boss in spec.bosses:
        bosses.append(_normalize_boss(boss, seen))
    return PrintSpec(
        process=process,
        filament=filament,
        overrides=overrides,
        bosses=tuple(bosses),
        bbox_min=_point(spec.bbox_min, "bbox min") if spec.bbox_min is not None else None,
        bbox_max=_point(spec.bbox_max, "bbox max") if spec.bbox_max is not None else None,
    )


def solid_cylinder(boss: InsertBoss) -> SolidCylinder:
    """The modifier volume. Margin is applied here, once."""
    boss = _normalize_boss(boss, set())
    axis = _unit(boss.axis)
    start = _add(boss.center, _scale(axis, -boss.margin))
    return SolidCylinder(
        name=boss.name,
        start=start,
        axis=axis,
        length=boss.depth + 2.0 * boss.margin,
        radius=boss.diameter / 2.0 + boss.margin,
    )


def write_print_json(path: Path, spec: PrintSpec) -> None:
    spec = normalize_spec(spec)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec.to_json(), indent=2) + "\n", encoding="utf-8")


def load_print_json(path: Path) -> PrintSpec | None:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CommandError(f"{path} is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CommandError(f"{path} must be an object")
    version = data.get("version", 1)
    if version != 1:
        raise CommandError(f"{path} version {version} is not supported")
    bosses = []
    for item in data.get("bosses") or []:
        if not isinstance(item, dict):
            raise CommandError(f"{path} has a boss that is not an object")
        try:
            bosses.append(
                InsertBoss(
                    name=str(item["name"]),
                    center=_point(item["center"], "center"),
                    axis=_point(item["axis"], "axis"),
                    diameter=float(item["diameter"]),
                    depth=float(item["depth"]),
                    margin=float(item["margin"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CommandError(f"{path} has an invalid boss: {exc}") from exc
    bbox = data.get("bbox") or {}
    bbox_min = bbox_max = None
    if bbox:
        if not isinstance(bbox, dict) or "min" not in bbox or "max" not in bbox:
            raise CommandError(f"{path} bbox must have min and max")
        bbox_min = _point(bbox["min"], "bbox min")
        bbox_max = _point(bbox["max"], "bbox max")
    overrides = data.get("overrides") or {}
    if not isinstance(overrides, dict):
        raise CommandError(f"{path} overrides must be an object")
    return normalize_spec(
        PrintSpec(
            process=data.get("process"),
            filament=data.get("filament"),
            overrides={str(key): value for key, value in overrides.items()},
            bosses=tuple(bosses),
            bbox_min=bbox_min,
            bbox_max=bbox_max,
        )
    )


def _normalize_boss(boss: InsertBoss, seen: set[str]) -> InsertBoss:
    if not isinstance(boss, InsertBoss):
        raise CommandError("bosses must be InsertBoss values")
    name = boss.name.strip()
    if not name or any(ch in name for ch in "\"<>&"):
        raise CommandError(f"boss name {boss.name!r} is empty or has reserved characters")
    if name in seen:
        raise CommandError(f"duplicate boss name {name}")
    seen.add(name)
    diameter = float(boss.diameter)
    depth = float(boss.depth)
    margin = float(boss.margin)
    if diameter <= 0 or depth <= 0:
        raise CommandError(f"boss {name} diameter and depth must be positive")
    if margin < 0:
        raise CommandError(f"boss {name} margin cannot be negative")
    center = _point(boss.center, f"boss {name} center")
    axis = _point(boss.axis, f"boss {name} axis")
    if math.sqrt(sum(v * v for v in axis)) <= 1e-9:
        raise CommandError(f"boss {name} axis has no length")
    return InsertBoss(name=name, center=center, axis=axis, diameter=diameter, depth=depth, margin=margin)


def _point(value, label: str) -> tuple[float, float, float]:
    if value is None or len(value) != 3:
        raise CommandError(f"{label} must be x, y, z")
    try:
        return (float(value[0]), float(value[1]), float(value[2]))
    except (TypeError, ValueError) as exc:
        raise CommandError(f"{label} must be three numbers") from exc


def _unit(vector: tuple[float, float, float]) -> tuple[float, float, float]:
    length = math.sqrt(sum(v * v for v in vector))
    return (vector[0] / length, vector[1] / length, vector[2] / length)


def _add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale(vector, factor: float):
    return (vector[0] * factor, vector[1] * factor, vector[2] * factor)
