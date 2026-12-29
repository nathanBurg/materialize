"""Print crown on bed. Flip around X to assemble."""

import importlib.util
from pathlib import Path

from build123d import Box, Cylinder, Pos, Rot

_spec = importlib.util.spec_from_file_location("irrigation", Path(__file__).with_name("irrigation.py"))
irrigation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(irrigation)
thread = irrigation.thread
turned = irrigation.turned

PART_NAME = "irrigation_valve_cap"
TARGET_PRINTER = "p1s"


def make_part():
    blank = Pos(Z=6.75) * Cylinder(9.8, 13.5)
    grip = [
        Rot(Z=i * 15) * Pos(9.8, 0, 6.75) * Box(0.8, 0.9, 13.5) for i in range(1, 24)
    ]
    pointer = Pos(10, 0, 6.75) * Box(1.6, 1.5, 13.5)
    skirt = blank.fuse(pointer, *grip).cut(Pos(Z=2) * thread(12, 0.35))
    needle = turned((0, 1), (2.2, 1), (2.2, 18), (1.1, 22), (0.9, 22.5), (0, 22.5))
    return skirt.fuse(needle)
