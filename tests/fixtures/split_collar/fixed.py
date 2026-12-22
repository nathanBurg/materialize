"""Split collar with a real back relief and longer, thinner tabs.

Same 28 mm split ring and the same M3 clearance holes. The tabs are longer
and thinner, and the back wall is notched wider than the slot so the ring
can ovalize onto the tube. ``FUNCTIONS`` does not define this shape.

Under the 333 N screw preload the tab-root fillet from the continuum solve
is above the allowable, so ``verify`` fails this module. Grip stays
unverified until the printed bore and slot gap are measured. The solid is
the relieved collar; it was not stiffened or weakened to change that result.
"""

import importlib.util
from pathlib import Path

from materialize.verify.spec import FunctionSpec


def _collar():
    path = Path(__file__).resolve().parent / "geometry.py"
    spec = importlib.util.spec_from_file_location("split_collar_geometry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.collar


PART_NAME = "split_collar_fixed"
CHECK_OPT_OUT = {"print": "modeled around the origin, not seated on the bed"}

FUNCTIONS = [
    FunctionSpec(
        name="collar",
        kind="compliant_clamp",
        load_path="M3 screw through the tab holes, closing the relieved ring onto the tube",
        material="pla",
        orientation="bore axis Z, tab thickness in Y so the bend stays in the layer plane",
        thickness_axis="y",
        safety_factor=1.5,
        screw_diameter_mm=3.0,
        screw_hole_mm=3.2,
        torque_nm=0.2,
        torque_coefficient=0.2,
        tube_od_mm=20.0,
        friction=0.25,
        required_grip_n=15.0,
        tube_tolerance_mm=0.05,
        length_mm=18.0,
        width_mm=10.0,
        thickness_mm=1.6,
        gap_mm=1.2,
    )
]


def make_part():
    spec = FUNCTIONS[0]
    return _collar()(
        spec.length_mm,
        spec.width_mm,
        spec.thickness_mm,
        spec.gap_mm,
        relief=8.0,
    )
