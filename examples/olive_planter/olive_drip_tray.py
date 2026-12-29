"""Low overflow lip and six open-ended bearers with integral stops."""
from build123d import Axis, Plane, Polygon, Rot, extrude, revolve

PART_NAME = "olive_drip_tray"
TARGET_PRINTER = "p1s"
FLOOR = 2.4
SEAT = FLOOR + 15


def make_part():
    dish = revolve(Plane.XZ * Polygon(
        (0, 0), (115, 0), (122.5, 8.5), (122.5, 11.5),
        (122, 12), (120.5, 12), (120, 11.5), (115, FLOOR),
        (0, FLOOR), align=None), axis=Axis.Z)
    bearer = extrude(Plane.XZ * Polygon(
        (35, FLOOR), (105, FLOOR), (105, SEAT + 4),
        (102, SEAT + 4), (101, SEAT + 3), (101, SEAT),
        (37, SEAT), (35, SEAT - 2), align=None), amount=1.3, both=True)
    return dish.fuse(*(Rot(Z=a + 7.5) * bearer for a in range(0, 360, 60)))
