"""Small milled optics mount in 6 mm 6061 plate.

A rectangular pocket with a 2 mm corner radius is the optic seat. One hole
on the +X side is the M3 tap drill. The thread itself is not in the solid;
the process spec declares it. The spindle axis is +Z.

Original geometry. It is not taken from a vendor drawing.
"""

from build123d import Axis, Box, Cylinder, Pos, fillet

from materialize.manufacture import ProcessSpec, ThreadSpec

PART_NAME = "optics_mount"


def process_spec(thickness: float = 6.0, **_params) -> ProcessSpec:
    return ProcessSpec(
        process="cnc_milling",
        material="6061-T6 aluminum",
        stock_thickness_mm=thickness,
        finish="as_machined",
        threads=(
            ThreadSpec(
                thread="M3x0.5",
                depth_mm=4.0,
                kind="tapped",
                note="One hole on the +X side of the pocket. The solid shows the 2.5 mm tap drill, not the thread.",
            ),
        ),
        tolerance_notes=("Pocket floor flat within 0.05 mm.",),
        critical_faces=("pocket_floor", "top"),
        notes=("Pocket corner radius is 2 mm, for a 4 mm end mill.",),
        design_id=PART_NAME,
        design_version="1",
    )


def make_part(
    length: float = 40.0,
    width: float = 28.0,
    thickness: float = 6.0,
    pocket_length: float = 16.0,
    pocket_width: float = 12.0,
    pocket_depth: float = 2.5,
    corner_radius: float = 2.0,
    tap_drill: float = 2.5,
    tap_drill_depth: float = 4.5,
):
    if min(length, width, thickness, pocket_length, pocket_width, pocket_depth, corner_radius, tap_drill, tap_drill_depth) <= 0:
        raise ValueError("dimensions must be positive")
    if pocket_depth >= thickness:
        raise ValueError("pocket must leave a floor")
    if tap_drill_depth >= thickness:
        raise ValueError("tap drill must leave a floor")
    if pocket_length >= length - 4 or pocket_width >= width - 4:
        raise ValueError("pocket must leave a wall")
    if corner_radius * 2 >= min(pocket_length, pocket_width):
        raise ValueError("corner radius does not fit the pocket")

    base = Pos(0, 0, thickness / 2) * Box(length, width, thickness)
    # The tool stands 0.5 mm proud of the top so the cut is not coplanar.
    tool_height = pocket_depth + 0.5
    floor = thickness - pocket_depth
    tool = Pos(0, 0, floor + tool_height / 2) * Box(pocket_length, pocket_width, tool_height)
    tool = fillet(tool.edges().filter_by(Axis.Z), radius=corner_radius)
    part = base - tool
    hole_height = tap_drill_depth + 0.5
    hole_bottom = thickness - tap_drill_depth
    hole = Pos(length / 2 - 6.0, 0, hole_bottom + hole_height / 2) * Cylinder(tap_drill / 2, hole_height)
    return part - hole
