"""Threaded anchor plate of the screw clamp.

A 62 x 32 x 14 mm stadium plate with a printed Tr8x2 internal thread. It sits
on the far side of the housing being pressed and holds the lead screw, so
turning the handle pulls the press puck down instead of pushing the screw out.
Print as modeled, thread axis vertical.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import internal_thread, stadium_z

PART_NAME = "screw_clamp_anchor"
# The Tr8x2 thread flanks sit 15 degrees from horizontal, so the overhang scan
# flags them. Printed threads like this bridge over a short span and were
# printed without supports.
CHECK_OPT_OUT = {"overhang": "printed Tr8x2 internal thread, flanks bridge over a short span"}


def make_part(length: float = 62.0, width: float = 32.0, thickness: float = 14.0):
    return internal_thread(stadium_z(length, width, 0, thickness), thickness)
