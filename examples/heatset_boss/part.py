"""Small block with one M3 heat-set insert boss.

The hole is the catalog boss from `heat_set_boss`, flipped so the insert
enters at (8, 8) on the top face along (0, 0, -1). The block is 24 x 16 x 8 mm
with its minimum corner at the origin. `insert_bosses()` declares the same
`InsertSpec` the solid is cut from. `print_spec` repeats that cavity so the
slicer keeps the plastic around it solid.
"""

from build123d import Box, Cylinder, Pos, Rot

from materialize.components.heat_set import INSERTS, heat_set_boss
from materialize.print_spec import InsertBoss, PrintSpec

PART_NAME = "heatset_boss"
SPEC = INSERTS["M3"]

LENGTH = 24.0
WIDTH = 16.0
HEIGHT = 8.0
HOLE_X = 8.0
HOLE_Y = 8.0
HOLE_DIAMETER = SPEC.hole_diameter_mm
HOLE_DEPTH = SPEC.depth_mm
BOSS_MARGIN = 2.0
HOLES = [
    {
        "x": HOLE_X,
        "y": HOLE_Y,
        "radius": HOLE_DIAMETER / 2.0,
        "z0": HEIGHT - HOLE_DEPTH,
        "z1": HEIGHT,
        "layer_height": 0.2,
    }
]


def print_spec(**_params) -> PrintSpec:
    return PrintSpec(
        process="structural",
        bosses=(
            InsertBoss(
                name="m3",
                center=(HOLE_X, HOLE_Y, HEIGHT),
                axis=(0.0, 0.0, -1.0),
                diameter=HOLE_DIAMETER,
                depth=HOLE_DEPTH,
                margin=BOSS_MARGIN,
            ),
        ),
    )


def insert_bosses():
    return [
        {
            "spec": SPEC,
            "origin": (HOLE_X, HOLE_Y, HEIGHT),
            "axis": (0.0, 0.0, -1.0),
        }
    ]


def make_part():
    block = Pos(LENGTH / 2, WIDTH / 2, HEIGHT / 2) * Box(LENGTH, WIDTH, HEIGHT)
    boss_height = SPEC.depth_mm + 1.5
    # The catalog boss is +Z from its base. Subtracting it from a matching
    # blank leaves the hole and the dimple, which then enter from the top.
    blank = Pos(0, 0, boss_height / 2) * Cylinder(SPEC.boss_diameter_mm / 2, boss_height)
    void = blank - heat_set_boss(SPEC, height=boss_height)
    placed = Pos(HOLE_X, HOLE_Y, HEIGHT) * Rot(180, 0, 0) * void
    return block - placed
