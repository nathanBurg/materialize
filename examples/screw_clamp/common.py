"""Solid helpers shared by the screw clamp parts and its assembly.

All dimensions are millimetres. Cutting tools extend past the faces they open
by a few tenths so coincident faces do not leave a thin membrane.
"""

from math import tan, radians

from build123d import Box, Cylinder, Helix, Plane, Polygon, Pos, sweep

NUT_TOTAL_H = 15.0
NUT_FLANGE_T = 3.5
NUT_BODY_OD = 10.5
NUT_HOLE_D = 3.5
PITCH = 2.0
THREAD_ALLOWANCE = 0.15  # radial, for FDM
BOLTS = [(8, 0), (0, 8), (-8, 0), (0, -8)]


def cyl_z(x, y, z0, z1, diameter):
    if z1 - z0 <= 0 or diameter <= 0:
        raise ValueError("cylinder needs a positive height and diameter")
    return Pos(x, y, (z0 + z1) / 2) * Cylinder(diameter / 2, z1 - z0)


def stadium_z(length, width, z0, z1):
    """Stadium prism centered on the origin, long axis along X, spanning z0..z1."""
    straight = max(length - width, 0.01)
    radius = width / 2
    core = Box(straight, width, z1 - z0)
    ends = Pos(straight / 2, 0, 0) * Cylinder(radius, z1 - z0) + Pos(-straight / 2, 0, 0) * Cylinder(radius, z1 - z0)
    return Pos(0, 0, (z0 + z1) / 2) * (core + ends)


def subtract(part, cuts):
    for cut in cuts:
        part = part - cut
    return part


def _thread_half_width(r):
    # ISO 2901 Tr8x2 axial section: at the basic pitch radius each groove is P/2 wide.
    return PITCH / 4 - (r - 3.5) * tan(radians(15))


def internal_thread(blank, height):
    """Cut a right-hand Tr8x2 internal thread through a blank on the Z axis."""
    c = THREAD_ALLOWANCE
    a, b = 2.8, 4.25
    profile = Plane.XZ * Polygon(
        (a + c, -_thread_half_width(a)), (b + c, -_thread_half_width(b)),
        (b + c, _thread_half_width(b)), (a + c, _thread_half_width(a)),
        align=None,
    )
    groove = Pos(Z=-2) * sweep(profile, path=Helix(PITCH, height + 4, 3.5 + c), is_frenet=True)
    return blank - groove - cyl_z(0, 0, -1, height + 1, 6 + 2 * c)



def lead_screw(z0, z1):
    """Tr8x2 lead screw envelope, nominal 8 mm major diameter, from z0 to z1.

    The purchased screw is drawn as its major-diameter cylinder. Its thread
    engagement with the printed anchor is represented by that envelope.
    """
    return cyl_z(0, 0, z0, z1, 8.0)
