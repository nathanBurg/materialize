"""Load the generic machining rules.

Shop limits live in rules.toml so a warning threshold is data, not a constant
buried in the check. There is one file and no vendor profiles.
"""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from materialize.manufacture.errors import ManufactureError

_PLATE_KEYS = (
    "min_hole_diameter_mm",
    "min_hole_diameter_over_thickness",
    "min_hole_to_edge_mm",
    "min_hole_to_edge_over_thickness",
    "thickness_tolerance_mm",
    "max_wall_tilt_deg",
)
_CNC_KEYS = (
    "min_internal_corner_radius_mm",
    "min_wall_thickness_mm",
    "vertical_tolerance_deg",
    "stock_tolerance_mm",
)


@dataclass(frozen=True)
class PlateRules:
    min_hole_diameter_mm: float
    min_hole_diameter_over_thickness: float
    min_hole_to_edge_mm: float
    min_hole_to_edge_over_thickness: float
    thickness_tolerance_mm: float
    max_wall_tilt_deg: float


@dataclass(frozen=True)
class CncRules:
    min_internal_corner_radius_mm: float
    min_wall_thickness_mm: float
    vertical_tolerance_deg: float
    stock_tolerance_mm: float


@dataclass(frozen=True)
class Rules:
    plate_cutting: PlateRules
    cnc_milling: CncRules


def default_rules_path() -> Path:
    env = os.environ.get("MATERIALIZE_MANUFACTURE_RULES")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "rules.toml"


def load_rules(path: Path | None = None) -> Rules:
    path = Path(path) if path is not None else default_rules_path()
    if not path.is_file():
        raise ManufactureError(f"manufacturing rules not found: {path}")
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    if not isinstance(data, dict):
        raise ManufactureError(f"{path} must be a TOML table")
    return Rules(
        plate_cutting=PlateRules(**_section(data, "plate_cutting", _PLATE_KEYS, path)),
        cnc_milling=CncRules(**_section(data, "cnc_milling", _CNC_KEYS, path)),
    )


def _section(data: dict, name: str, keys: tuple[str, ...], path: Path) -> dict[str, float]:
    raw = data.get(name)
    if not isinstance(raw, dict):
        raise ManufactureError(f"{path} is missing [{name}]")
    values = {}
    for key in keys:
        if key not in raw:
            raise ManufactureError(f"{path} [{name}] is missing {key}")
        values[key] = _non_negative(raw[key], f"{name}.{key}")
    if name == "plate_cutting" and not 0 < values["max_wall_tilt_deg"] < 45:
        raise ManufactureError("plate_cutting.max_wall_tilt_deg must be between 0 and 45")
    if name == "cnc_milling" and not 0 < values["vertical_tolerance_deg"] < 45:
        raise ManufactureError("cnc_milling.vertical_tolerance_deg must be between 0 and 45")
    return values


def _non_negative(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ManufactureError(f"{label} must be a number")
    number = float(value)
    if number < 0 or number != number or number == float("inf"):
        raise ManufactureError(f"{label} must be zero or positive")
    return number
