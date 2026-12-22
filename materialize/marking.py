"""Marking settings for part IDs. Marking is off until a part or project turns it on.

A part module sets `MARKING = {"text_height_mm": 4, "depth_mm": 0.4}`. Production
values come from the marking coupon print. `style` is "deboss" or "emboss".
The serial is plain text, read by OCR.
"""

import math
from dataclasses import dataclass

from materialize.errors import CommandError

STYLES = ("deboss", "emboss")


@dataclass(frozen=True)
class Marking:
    text_height_mm: float
    depth_mm: float
    style: str = "deboss"


def _number(raw, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise CommandError(f"MARKING {name} must be a finite positive number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise CommandError(f"MARKING {name} must be a finite positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise CommandError(f"MARKING {name} must be a finite positive number")
    return value


def marking_spec(module) -> Marking | None:
    """The module's marking settings, or None when the part declares none."""
    raw = getattr(module, "MARKING", None)
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw.keys() <= {"text_height_mm", "depth_mm", "style"}:
        raise CommandError("MARKING must be a dict with only text_height_mm, depth_mm, and style")
    if "text_height_mm" not in raw or "depth_mm" not in raw:
        raise CommandError("MARKING needs text_height_mm and depth_mm; style is optional")
    spec = Marking(
        _number(raw["text_height_mm"], "text_height_mm"),
        _number(raw["depth_mm"], "depth_mm"),
        raw.get("style", "deboss"),
    )
    if spec.style not in STYLES:
        raise CommandError(f"MARKING style is one of {STYLES}")
    return spec
