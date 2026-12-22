"""Manifest schema for one machining bundle.

The manifest describes the geometry file. It does not hash itself.
"""

import math
import re
from datetime import datetime

from materialize.manufacture.errors import ManufactureError

SCHEMA_VERSION = "materialize.manufacture.v1"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REQUIRED = (
    "schema",
    "generated_at",
    "design_id",
    "design_version",
    "git_sha",
    "process",
    "material",
    "stock_thickness_mm",
    "finish",
    "units",
    "step_schema",
    "geometry",
    "features",
    "warnings",
    "files",
)


def validate_manifest(data: dict) -> None:
    """Raise ManufactureError when `data` is not a Phase 1 bundle manifest."""
    if not isinstance(data, dict):
        raise ManufactureError("manifest must be an object")
    missing = [key for key in _REQUIRED if key not in data]
    if missing:
        raise ManufactureError(f"manifest is missing {', '.join(missing)}")
    if data["schema"] != SCHEMA_VERSION:
        raise ManufactureError(f"manifest schema must be {SCHEMA_VERSION}")
    _text(data["design_id"], "design_id")
    _text(data["design_version"], "design_version")
    _text(data["git_sha"], "git_sha")
    _text(data["material"], "material")
    _text(data["finish"], "finish")
    _timestamp(data["generated_at"])
    if data["units"] != "mm":
        raise ManufactureError("manifest units must be mm")
    process = data["process"]
    if process not in {"cnc_milling", "plate_cutting"}:
        raise ManufactureError("manifest process must be cnc_milling or plate_cutting")
    if data["stock_thickness_mm"] is None or _number(data["stock_thickness_mm"], "stock_thickness_mm") <= 0:
        raise ManufactureError("stock_thickness_mm must be positive")
    _geometry(data["geometry"])
    _features(data["features"])
    _warnings(data["warnings"])
    _files(data["files"], process, data["step_schema"])


def _geometry(value) -> None:
    if not isinstance(value, dict):
        raise ManufactureError("geometry must be an object")
    if type(value.get("solids")) is not int or value["solids"] != 1:
        raise ManufactureError("geometry.solids must be 1")
    if _number(value.get("volume_mm3"), "geometry.volume_mm3") <= 0:
        raise ManufactureError("geometry.volume_mm3 must be positive")
    box = value.get("bounding_box_mm")
    if not isinstance(box, dict):
        raise ManufactureError("geometry.bounding_box_mm must be an object")
    low = _point(box.get("min"), "bounding_box_mm.min")
    high = _point(box.get("max"), "bounding_box_mm.max")
    if any(left > right for left, right in zip(low, high)):
        raise ManufactureError("bounding box min exceeds max")


def _features(value) -> None:
    if not isinstance(value, dict):
        raise ManufactureError("features must be an object")
    for key in ("tolerance_notes", "critical_faces", "notes"):
        _string_list(value.get(key), key)
    threads = value.get("threads")
    if not isinstance(threads, list):
        raise ManufactureError("features.threads must be a list")
    for thread in threads:
        if not isinstance(thread, dict):
            raise ManufactureError("a thread must be an object")
        if thread.get("kind") not in {"tapped", "threaded"}:
            raise ManufactureError("thread kind must be tapped or threaded")
        _text(thread.get("thread"), "thread")
        if _number(thread.get("depth_mm"), "thread depth_mm") <= 0:
            raise ManufactureError("thread depth_mm must be positive")
        if not isinstance(thread.get("note", ""), str):
            raise ManufactureError("thread note must be a string")


def _warnings(value) -> None:
    if not isinstance(value, list):
        raise ManufactureError("warnings must be a list")
    for warning in value:
        if not isinstance(warning, dict):
            raise ManufactureError("a warning must be an object")
        _text(warning.get("code"), "warning code")
        _text(warning.get("message"), "warning message")


def _files(value, process: str, step_schema) -> None:
    if not isinstance(value, dict) or len(value) != 1:
        raise ManufactureError("files must contain the one geometry file")
    name, record = next(iter(value.items()))
    if not isinstance(record, dict):
        raise ManufactureError("file record must be an object")
    sha = record.get("sha256")
    if not isinstance(sha, str) or _SHA256.fullmatch(sha) is None:
        raise ManufactureError("file sha256 must be 64 lowercase hex characters")
    if type(record.get("bytes")) is not int or record["bytes"] < 0:
        raise ManufactureError("file bytes must be a non-negative integer")
    role = record.get("role")
    if process == "cnc_milling":
        if name != "model.step" or role != "solid":
            raise ManufactureError("cnc_milling files must be model.step with role solid")
        if step_schema not in {"AP214", "AP242"}:
            raise ManufactureError("cnc_milling step_schema must be AP214 or AP242")
    else:
        if name != "profile.dxf" or role != "profile":
            raise ManufactureError("plate_cutting files must be profile.dxf with role profile")
        if step_schema is not None:
            raise ManufactureError("plate_cutting step_schema must be null")


def _string_list(value, field: str) -> None:
    # An empty list is valid. A blank string is not.
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ManufactureError(f"features.{field} must be a list of strings")


def _point(value, field: str) -> list[float]:
    if not isinstance(value, list) or len(value) != 3:
        raise ManufactureError(f"{field} must be three numbers")
    return [_number(item, field) for item in value]


def _text(value, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ManufactureError(f"{field} must be a non-empty string")


def _timestamp(value) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ManufactureError("generated_at must be an ISO-8601 time")
    text = value.replace("Z", "+00:00")
    try:
        datetime.fromisoformat(text)
    except ValueError as exc:
        raise ManufactureError("generated_at must be an ISO-8601 time") from exc


def _number(value, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ManufactureError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ManufactureError(f"{field} must be finite")
    return number
