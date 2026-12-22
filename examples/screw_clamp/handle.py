"""Drive handle of the screw clamp.

An 86 x 29 x 10 mm grip with a pocket for the brass flange nut stem and four
2.5 mm pilots. Four M3x10 screws pass through the nut flange and form their own
threads in the pilots, locking the nut to the handle. Print as modeled.
"""

from build123d import Axis, Pos, fillet

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import BOLTS, NUT_BODY_OD, cyl_z, stadium_z, subtract

PART_NAME = "screw_clamp_handle"


def make_part(length: float = 86.0, width: float = 29.0, thickness: float = 10.0):
    grip = stadium_z(length, width, 0, thickness)
    # Round only the top rim so the bottom face stays flat on the bed.
    rim = grip.edges().filter_by(Axis.Z, reverse=True).group_by(Axis.Z)[-1]
    grip = fillet(rim, 2)
    return subtract(grip, [cyl_z(0, 0, -1, thickness + 1, NUT_BODY_OD + 0.5),
                           *(cyl_z(x, y, -1, thickness + 1, 2.5) for x, y in BOLTS)])
