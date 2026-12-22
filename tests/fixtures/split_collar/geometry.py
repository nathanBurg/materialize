"""Split collar with two screw tabs, as printed.

Bore axis is Z. The ring is 4 mm of wall on a 20 mm bore (28 mm outside
diameter) unless ``wall`` says otherwise. A slot on +X opens the bore all the
way through the wall. The tabs stick out on +X and the gap between them is
along Y, so the screw axis is Y. An M3 clearance hole goes through both tabs.

``relief`` cuts a wide notch in the back wall and leaves a 1 mm hinge. A notch
only as wide as the slot does not change the ring, so a relief that is not
wider than the gap is ignored. The functional check meshes this solid. It does
not read the tab numbers off ``FunctionSpec``.
"""

from build123d import Box, Cylinder, Pos, Rot


def collar(
    length: float,
    width: float,
    thickness: float,
    gap: float,
    bore: float = 20.0,
    wall: float = 4.0,
    screw_diameter: float = 3.2,
    relief: float = 0.0,
):
    outer = bore + 2.0 * wall
    ring = Cylinder(outer / 2, width) - Cylinder(bore / 2, width + 2)
    # The printed slot. Centered on +X, it reaches from outside the ring
    # through the bore wall. There is no ligament left at the bore.
    slot = Pos(outer / 4, 0, 0) * Box(outer / 2 + 2, gap, width + 2)
    reach = outer / 2
    offset = gap / 2 + thickness / 2
    overlap = 1.0
    tab_a = Pos(reach + length / 2 - overlap, offset, 0) * Box(length, thickness, width)
    tab_b = Pos(reach + length / 2 - overlap, -offset, 0) * Box(length, thickness, width)
    solid = ring - slot + tab_a + tab_b
    if screw_diameter > 0:
        hole_x = reach + max(length * 0.55, screw_diameter)
        hole = Pos(hole_x, 0, 0) * Rot(90, 0, 0) * Cylinder(
            screw_diameter / 2, thickness * 2 + gap + 8
        )
        solid = solid - hole
    # The old relief box used the slot gap as its width, so it recut the same
    # slit and the ring stiffness did not change. A real relief is wider than
    # that slot and stops 1 mm short of the bore, leaving a hinge.
    if relief > gap + 0.5:
        hinge = 1.0
        depth = max(wall - hinge, 0.5)
        center_x = -(bore / 2.0 + hinge + depth / 2.0)
        notch_z = max(width * 0.7, 1.0)
        solid = solid - Pos(center_x, 0, 0) * Box(depth + 0.4, relief, notch_z)
    return solid
