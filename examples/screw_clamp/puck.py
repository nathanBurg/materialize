"""Press puck of the screw clamp.

A 32 mm flange with a narrower nose that bears on the outer ring of a 608
bearing. The nose is 21.6 mm across where it touches the bearing and relieved
to 19.8 mm behind that, so it presses the outer ring without touching the
shield. The 8.6 mm center bore slides over the Tr8x2 lead screw. Print with
the thrust face down, as modeled.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import cyl_z

PART_NAME = "screw_clamp_puck"


def make_part(
    flange_d: float = 32.0,
    flange_t: float = 5.0,
    nose_d: float = 21.6,
    relief_d: float = 19.8,
    nose_h: float = 1.0,
    bore_d: float = 8.6,
):
    base = cyl_z(0, 0, 0, flange_t, flange_d) + cyl_z(0, 0, flange_t, flange_t + nose_h, nose_d)
    return base - cyl_z(0, 0, -1, flange_t + nose_h + 1, bore_d) - cyl_z(0, 0, flange_t - 0.5, flange_t + nose_h + 1, relief_d)
