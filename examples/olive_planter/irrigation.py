"""Common rim, slide and fluid fittings. All dimensions in mm."""

from build123d import Face, Shell, Keep, Box, Kind, offset
from build123d import (
    Axis,
    Cylinder,
    Plane,
    Polygon,
    Pos,
    Rot,
    Solid,
    Wire,
    Edge,
    extrude,
    revolve,
)


BARB_AXIS_Y = 22.0
BARB_CREST_OD = 4.6


def turned(*points):
    return revolve(Plane.XZ * Polygon(*points, align=None), axis=Axis.Z)


def key(clearance=0):
    # One clipped corner prevents insertion with the discharge facing out.
    outline = Polygon((-2, -9), (2, -9), (2, 15), (0, 17), (-2, 17), align=None)
    if clearance:
        outline = offset(outline, amount=clearance, kind=Kind.INTERSECTION)
    return extrude(outline, amount=5)


def mount(radius, height):
    return Pos(radius - 5.6, -4, height - 4)


def irrigate(shell, inner, radius, height, count, diameter):
    r, h = radius, height
    # Blend into the existing wall, leaving the lifting flare intact.
    ledge = turned(
        (inner(h - 17) + 0.6, h - 17),
        (r - 16.8, h - 5.3),
        (r - 16.8, h),
        (r - 15.5, h),
        (r - 15.5, h - 4),
        (r - 9.5, h - 4),
        (r - 9.5, h),
        (r - 2.5, h),
        (r - 2.5, h - 1),
        (inner(h - 8) + 0.8, h - 8),
    )
    port = Pos(r - 12.5, 0, h - 11) * Cylinder(diameter / 2, 20)
    drains = [Rot(Z=(i + 0.5) * 360 / count) * port for i in range(count)]
    # Retain a continuous outer lip and a full-width pad under the key.
    relief = turned(
        (r - 8.2, h - 4.5), (r - 3, h - 4.5), (r - 3, h + 1), (r - 8.2, h + 1)
    )
    relief = relief.cut(Pos(r - 5, 0, h) * Box(20, 34, 12))
    return shell.fuse(ledge).cut(mount(r, h) * key(0.35), relief, *drains)


def barb(crest=BARB_CREST_OD):
    profile = [(0, 0), (1.9, 0)]
    for z in (1, 4, 7):
        profile.extend(
            [
                (1.9, z),
                (crest / 2, z + (crest / 2 - 1.9) * 1.025),
                (crest / 2, z + 0.8),
                (1.9, z + 2.8),
            ]
        )
    return turned(*profile, (1.9, 11), (1.6, 12), (0, 12))


def thread(length, clearance=0):
    # Ruled helicoids between four coaxial helices per turn.
    def rail(r, z):
        return Edge.make_helix(3, length + 6, r + clearance, center=(0, 0, z - 3))

    edges = [
        rail(r, z)
        for r, z in [(8, -0.25), (8, 0.25), (7.15, 1.25), (7.15, 1.75), (8, 2.75)]
    ]
    sides = [Face.make_surface_from_curves(a, b) for a, b in zip(edges, edges[1:])]
    # Trim to height then close the planar boundaries.
    sides = [
        s.split(Plane.XY, keep=Keep.TOP).split(
            Plane.XY.offset(length), keep=Keep.BOTTOM
        )
        for s in sides
    ]
    wall = Shell(sides)
    caps = [
        Face(w)
        for w in Wire.combine(
            [e for e in wall.edges() if e.bounding_box().size.Z < 0.001]
        )
    ]
    return Solid(Shell(sides + caps))
