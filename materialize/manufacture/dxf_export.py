"""DXF profile for a flat plate, 1:1 in millimeters.

The writer is small on purpose. ezdxf's own saver stamps GUIDs and a clock,
so the bytes would change every run. Group codes here are the R2000 subset
ezdxf reads back: a closed outline, closed cutouts, and circles for holes.
Contours are already closed when they arrive from the plate section.
"""

from pathlib import Path

from materialize.glb import atomic_write
from materialize.manufacture.errors import ManufactureError
from materialize.manufacture.geometry import CircleContour, PlateProfile, PolyContour

OUTLINE = "OUTLINE"
CUTOUTS = "CUTOUTS"
HOLES = "HOLES"


def write_profile_dxf(profile: PlateProfile, path: Path) -> None:
    entities: list[str] = []
    _emit(entities, profile.outer, OUTLINE)
    for cutout in profile.cutouts:
        _emit(entities, cutout, CUTOUTS)
    for hole in profile.holes:
        _emit(entities, hole, HOLES)
    if not entities:
        raise ManufactureError("plate profile has no contours")
    body = [
        "0",
        "SECTION",
        "2",
        "HEADER",
        "9",
        "$ACADVER",
        "1",
        "AC1015",
        "9",
        "$INSUNITS",
        "70",
        "4",
        "9",
        "$MEASUREMENT",
        "70",
        "1",
        "0",
        "ENDSEC",
        "0",
        "SECTION",
        "2",
        "ENTITIES",
        *entities,
        "0",
        "ENDSEC",
        "0",
        "EOF",
        "",
    ]
    atomic_write(Path(path), "\n".join(body).encode("ascii"))


def _emit(entities: list[str], contour, layer: str) -> None:
    if isinstance(contour, CircleContour):
        entities.extend(
            [
                "0",
                "CIRCLE",
                "100",
                "AcDbEntity",
                "8",
                layer,
                "100",
                "AcDbCircle",
                "10",
                _fmt(contour.center[0]),
                "20",
                _fmt(contour.center[1]),
                "30",
                "0",
                "40",
                _fmt(contour.radius),
            ]
        )
        return
    if not isinstance(contour, PolyContour):
        raise ManufactureError(f"unknown contour {type(contour).__name__}")
    if len(contour.vertices) < 3:
        raise ManufactureError("a closed contour needs at least 3 vertices")
    entities.extend(
        [
            "0",
            "LWPOLYLINE",
            "100",
            "AcDbEntity",
            "8",
            layer,
            "100",
            "AcDbPolyline",
            "90",
            str(len(contour.vertices)),
            "70",
            "1",
            "43",
            "0",
        ]
    )
    for x_coord, y_coord, bulge in contour.vertices:
        entities.extend(["10", _fmt(x_coord), "20", _fmt(y_coord)])
        if abs(bulge) > 5e-7:
            entities.extend(["42", _fmt(bulge)])


def _fmt(value: float) -> str:
    rounded = round(float(value), 6)
    if abs(rounded) < 5e-7:
        rounded = 0.0
    text = f"{rounded:.6f}".rstrip("0").rstrip(".")
    return text or "0"
