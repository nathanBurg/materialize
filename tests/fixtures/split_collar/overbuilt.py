"""Split collar as it was printed.

28 mm outside diameter, 20 mm bore, a full split on +X, and short thick tabs
with an M3 clearance hole. This is the solid that was printed. It is not a
larger unsplit ring. ``verify`` does not pass it: grip stays unverified
until the printed bore and slot gap are measured. The tab-root fillet and
the process-zone stress are under the allowable. ``FUNCTIONS`` names the
screw, the tube, and the allowable. The shape is ``make_part()``.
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


PART_NAME = "split_collar_overbuilt"
CHECK_OPT_OUT = {"print": "modeled around the origin, not seated on the bed"}

FUNCTIONS = [
    FunctionSpec(
        name="collar",
        kind="compliant_clamp",
        load_path="M3 screw through the tab holes, closing the split onto the tube",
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
        length_mm=12.0,
        width_mm=16.0,
        thickness_mm=8.0,
        gap_mm=1.2,
    )
]


def make_part():
    spec = FUNCTIONS[0]
    return _collar()(spec.length_mm, spec.width_mm, spec.thickness_mm, spec.gap_mm)
