"""Upright olive planter. Coordinates are in millimetres from the bed."""
import importlib.util
from pathlib import Path

from build123d import Axis, Plane, Polygon, Pos, Rot, extrude, revolve

_spec = importlib.util.spec_from_file_location("irrigation", Path(__file__).with_name("irrigation.py"))
irrigation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(irrigation)
irrigate = irrigation.irrigate

RIM = 122.5
HEIGHT = 240
PART_NAME = "olive_pot"
TARGET_PRINTER = "p1s"
WALL = 2.6
FLOOR = 2.4
KNEE = 142
SLOPE = 17 / KNEE


def inner(z):
    if z <= KNEE:
        return 100 + SLOPE * z - WALL
    return 117 + (z - KNEE) / (232 - KNEE) - WALL


def turned(*points):
    return revolve(Plane.XZ * Polygon(*points, align=None), axis=Axis.Z)


def make_part():
    shell = turned(
        (0, 0), (99.5, 0), (100 + SLOPE * .6, .6),
        (117, KNEE), (118, 232), (122.5, 237), (122.5, 239), (121.5, 240),
        (119.5, 240), (118.5, 239), (inner(232), 232),
        (inner(KNEE), KNEE), (inner(FLOOR), FLOOR), (0, FLOOR),
    )
    # The rib ends disappear into the wall. Overlap ensures a reliable union.
    rib = extrude(Plane.XZ * Polygon(
        (inner(4) + .4, 4), (inner(10) - 2.5, 10),
        (inner(KNEE) - 2.5, KNEE), (inner(222) - 2.5, 222), (inner(228) + .4, 228),
        (inner(KNEE) + .4, KNEE), align=None), amount=1.25, both=True)
    shell = shell.fuse(*(Rot(Z=a) * rib for a in range(0, 360, 60)))

    # Flare both mouths of each through-hole by 0.5 mm over 0.6 mm.
    drain = turned((0, -1), (5.5, -1), (5.5, 0), (5, .6),
                   (5, FLOOR - .6), (5.5, FLOOR), (5.5, 4), (0, 4))
    holes = [drain]
    for radius, count in [(32, 12), (61, 18), (88, 24)]:
        holes.extend(Rot(Z=i * 360 / count) * Pos(X=radius) * drain
                     for i in range(count))
    return irrigate(shell.cut(*holes), inner, RIM, HEIGHT, 12, 2.8)
