"""Flat 6061 frame plate, 3 mm, for a plate-cutting service.

Four M3 clearance holes and a rectangular window. The solid is a constant
3 mm extrusion, so the machining export is a DXF profile rather than a STEP
solid. It is not bent. A flat heat spreader in the same stock is the same
kind of part: one thickness, a closed outline, and cutouts.

Original geometry. It is not taken from a vendor drawing.
"""

from build123d import Box, Cylinder, Pos

from materialize.manufacture import ProcessSpec

PART_NAME = "frame_plate"


def process_spec(thickness: float = 3.0, **_params) -> ProcessSpec:
    return ProcessSpec(
        process="plate_cutting",
        material="6061-T6 aluminum",
        stock_thickness_mm=thickness,
        finish="deburred",
        tolerance_notes=("Mounting-hole pattern within ±0.1 mm.",),
        critical_faces=("top", "bottom"),
        notes=("Corner holes are M3 clearance, 3.4 mm, not tapped.",),
        design_id=PART_NAME,
        design_version="1",
    )


def make_part(
    length: float = 80.0,
    width: float = 40.0,
    thickness: float = 3.0,
    hole_diameter: float = 3.4,
    inset: float = 6.0,
    window_length: float = 30.0,
    window_width: float = 14.0,
):
    if min(length, width, thickness, hole_diameter, inset, window_length, window_width) <= 0:
        raise ValueError("dimensions must be positive")
    if hole_diameter >= 2 * inset:
        raise ValueError("hole does not fit the inset")
    if window_length >= length - 2 * inset or window_width >= width - 2 * inset:
        raise ValueError("window does not leave a border")
    plate = Pos(0, 0, thickness / 2) * Box(length, width, thickness)
    span = thickness + 2.0
    for x_coord in (-length / 2 + inset, length / 2 - inset):
        for y_coord in (-width / 2 + inset, width / 2 - inset):
            plate -= Pos(x_coord, y_coord, thickness / 2) * Cylinder(hole_diameter / 2, span)
    plate -= Pos(0, 0, thickness / 2) * Box(window_length, window_width, span)
    return plate
