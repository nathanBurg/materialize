"""Upright valve, tangential inlet and downward discharge."""

import importlib.util
from pathlib import Path

from build123d import Box, Cylinder, Plane, Polygon, Pos, Rectangle, Rot, extrude, loft

_spec = importlib.util.spec_from_file_location("irrigation", Path(__file__).with_name("irrigation.py"))
irrigation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(irrigation)
BARB_AXIS_Y = irrigation.BARB_AXIS_Y
BARB_CREST_OD = irrigation.BARB_CREST_OD
barb = irrigation.barb
key = irrigation.key
thread = irrigation.thread
turned = irrigation.turned

PART_NAME = "irrigation_valve_body"
TARGET_PRINTER = "p1s"


def passage(plane, z, length, rise=0):
    roof = Polygon(
        (-1.3, z - 1.1),
        (1.3, z - 1.1),
        (1.3, z + 0.5),
        (0, z + 2),
        (-1.3, z + 0.5),
        align=None,
    )
    start = plane * roof
    if rise:
        return loft([start, Pos(0, length, rise) * start], ruled=True)
    return extrude(start, amount=-length)


def make_part(crest=BARB_CREST_OD):
    # Leave a 4 mm landing for the stretched hose. The shoulder grows
    # 12 mm along Y in 12.3 mm of rise, starting inside the keyed foot.
    end = BARB_AXIS_Y + 4
    center = (end - 12) / 2
    depth = end + 12
    shoulder = loft(
        [
            Pos(0, 2.5, 4.2) * Rectangle(4, 23),
            Pos(0, center, 16.5) * Rectangle(23, depth),
        ]
    )
    block = Pos(0, center, 19.25) * Box(23, depth, 5.5)
    ticks = [
        Rot(Z=a) * Pos(10.9, 0, 22.25) * Box(1, 0.55, 0.5) for a in range(0, 360, 30)
    ]
    shell = key().fuse(
        shoulder,
        block,
        Pos(0, BARB_AXIS_Y, 22) * barb(crest),
        Pos(Z=22) * thread(9),
        *ticks,
    )
    # The inlet ends under the cone. Water leaving the seat travels
    # sideways through a peaked gallery and falls through the bevel.
    seat = turned(
        (0, 8.9), (1.1, 8.9), (1.1, 14), (2.2, 18), (3.9, 18), (3.9, 32), (0, 32)
    )
    return shell.cut(
        # Rise toward the inlet to stay above the sloping underside.
        # Overlap the gallery at the elbow, 0.8 mm below its centerline.
        Pos(0, BARB_AXIS_Y, 25.6) * Cylinder(1.1, 20.8),
        passage(Plane.XZ, 10, BARB_AXIS_Y, rise=6),
        seat,
        passage(Plane.YZ, 19.6, 8.6),
        Pos(-7, 0, 12) * Cylinder(1.2, 14),
    )
