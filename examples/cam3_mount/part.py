"""Raspberry Pi Camera Module 3 mount, tilted 30 degrees down.

The flat back sticks to a wall with VHB tape or bolts to a 2020 extrusion with
an M5 screw and T-nut through the slot. Mount it with the slot above the
camera so the lens looks down at the plate.

Board data from the official Camera Module 3 mechanical drawing
(RP-008153-DS): PCB 25 x 23.862 mm, four 2.2 mm holes on a 21 x 12.5 mm
pattern, 2.0 mm in from the side edges and from the top edge. M2 self-tapping
screws go into the 1.8 mm pilot holes in the standoffs.
"""

import math

from build123d import Axis, Box, Cylinder, Plane, Polyline, Pos, Rot, Vector, extrude, make_face

PART_NAME = "cam3_mount"

BOARD_W = 25.0
BOARD_H = 23.862
HOLE_DX = 21.0
HOLE_DY = 12.5
HOLE_FROM_TOP = 2.0


def make_part(
    tilt_deg: float = 30.0,
    base_w: float = 32.0,
    base_t: float = 3.0,
    slot_len: float = 9.0,
    slot_w: float = 5.4,
    standoff_h: float = 3.0,
    standoff_d: float = 4.4,
    pilot_d: float = 1.8,
    min_wedge: float = 2.0,
):
    if not 0 < tilt_deg < 60:
        raise ValueError("tilt_deg must be between 0 and 60")
    t = math.radians(tilt_deg)
    face_len = BOARD_H + 6.0
    ly = face_len * math.cos(t)
    rise = face_len * math.sin(t)
    slot_area = slot_len + 8.0
    base_l = ly + slot_area

    base = Pos(0, (ly - slot_area) / 2, base_t / 2) * Box(base_w, base_l, base_t)

    z0 = base_t
    pts = [
        (0.0, z0),
        (ly, z0),
        (ly, z0 + min_wedge),
        (0.0, z0 + min_wedge + rise),
    ]
    profile = make_face(Polyline(*[(0, y, z) for y, z in pts], close=True))
    wedge = Pos(-base_w / 2, 0, 0) * extrude(profile, amount=base_w, dir=(1, 0, 0))
    part = base + wedge

    normal = Vector(0, math.sin(t), math.cos(t))
    center = Vector(0, ly / 2, z0 + min_wedge + rise / 2)
    face = Plane(origin=center, x_dir=(1, 0, 0), z_dir=normal)

    top = BOARD_H / 2
    ys = [top - HOLE_FROM_TOP, top - HOLE_FROM_TOP - HOLE_DY]
    for y in ys:
        for x in (-HOLE_DX / 2, HOLE_DX / 2):
            loc = face * Pos(x, -y, 0)
            boss = loc * Pos(0, 0, standoff_h / 2) * Cylinder(standoff_d / 2, standoff_h)
            part = part + boss
            pilot = loc * Pos(0, 0, (standoff_h - 3.0) / 2) * Cylinder(pilot_d / 2, standoff_h + 3.0)
            part = part - pilot

    slot_cy = -slot_area / 2
    slot = Pos(0, slot_cy, base_t / 2) * (
        Box(slot_w, slot_len - slot_w, base_t + 2)
        + Pos(0, (slot_len - slot_w) / 2, 0) * Cylinder(slot_w / 2, base_t + 2)
        + Pos(0, -(slot_len - slot_w) / 2, 0) * Cylinder(slot_w / 2, base_t + 2)
    )
    part = part - slot
    return part
