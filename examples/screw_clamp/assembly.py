"""Screw clamp (Tr8x2 bearing press) assembled around a generic bearing housing.

Three printed parts, the anchor plate, the drive handle, and the press puck,
plus purchased hardware: a 100 mm Tr8x2 lead screw, a brass Tr8x2 flange nut,
four M3x10 screws, and a 608 bearing (22 mm OD, 8 mm bore, 7 mm wide). The
housing is a reference block with a 22.1 mm through bore.

The anchor plate sits under the housing and holds the screw. The bearing and
puck slide over the screw from above. The flange nut is locked to the handle,
so turning the handle drives the puck down and presses the bearing into the
bore. `progress` runs from 0.0 (bearing resting on the housing face) to 1.0
(bearing pressed in, puck flange at its stop on the housing face).

By default the housing is a cutaway (front quarter removed) so the bore,
bearing, and screw are visible in the viewer. Pass `cutaway=False` for a
closed housing.

Assembly Z points up, out of the housing entry face, which is at Z = 0.
Purchased parts are reference solids and are not sliced. Where the lead screw
passes through the threaded anchor, it is cut to the printed thread, and the
M3 shanks are drawn at the 2.5 mm pilot diameter, so no two parts overlap.
"""

import importlib.util
import sys
from pathlib import Path

from build123d import Box, Color, Compound, Pos, Rot

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    BOLTS,
    NUT_FLANGE_T,
    NUT_HOLE_D,
    NUT_TOTAL_H,
    PITCH,
    cyl_z,
    lead_screw,
    subtract,
)

PART_NAME = "screw_clamp"

HOUSING_L = 80.0
HOUSING_W = 56.0
HOUSING_H = 50.0
HOUSING_BORE_D = 22.1
BEARING_OD = 22.0
BEARING_ID = 8.0
BEARING_W = 7.0
NOSE_H = 1.0
PUCK_FLANGE_T = 5.0
SCREW_L = 100.0
ANCHOR_T = 14.0

FILAMENT = "#e08a3c"
STEEL = "#9aa3ad"
BRASS = "#d4a640"
HOUSING = "#5d7a99"


def make_assembly(progress: float = 0.0, cutaway: bool = True):
    if not 0.0 <= progress <= 1.0:
        raise ValueError("progress must be between 0.0 and 1.0")

    travel = (BEARING_W + NOSE_H) * progress
    # Top of the puck flange: the nut stem pushes on it.
    puck_top = BEARING_W + NOSE_H + PUCK_FLANGE_T - travel
    # The drive turns one revolution per pitch of travel.
    drive = Pos(Z=puck_top) * Rot(Z=-360 * travel / PITCH)

    housing = Pos(0, 0, -HOUSING_H / 2) * Box(HOUSING_L, HOUSING_W, HOUSING_H)
    housing = housing - cyl_z(0, 0, -HOUSING_H - 1, 1, HOUSING_BORE_D)
    if cutaway:
        # Remove the front quarter so the bore, bearing, and screw show.
        housing = housing - Pos(HOUSING_L / 4, -HOUSING_W / 4, -HOUSING_H / 2) * Box(
            HOUSING_L / 2 + 1, HOUSING_W / 2 + 1, HOUSING_H + 2
        )

    anchor_bottom = -HOUSING_H - ANCHOR_T
    parts = [
        _ref(housing, "housing", HOUSING),
        _placed(_printed("anchor"), "anchor", FILAMENT, Pos(Z=anchor_bottom)),
        _ref(lead_screw(anchor_bottom, anchor_bottom + SCREW_L) - Pos(Z=anchor_bottom) * _printed("anchor"), "lead_screw", STEEL),
        _ref(_ring(-travel, BEARING_W, BEARING_OD, BEARING_ID), "bearing_608", STEEL),
        _placed(_printed("puck"), "puck", FILAMENT, Pos(Z=puck_top) * Rot(X=180)),
        _placed(_brass_nut(), "flange_nut", BRASS, drive),
        _placed(
            _printed("handle"),
            "handle",
            FILAMENT,
            drive * Pos(Z=NUT_TOTAL_H - NUT_FLANGE_T - 10.0),
        ),
    ]
    for index, (x, y) in enumerate(BOLTS):
        # The M3 screws tap their own thread into the 2.5 mm pilots, so the
        # shank is drawn at the pilot diameter.
        screw = cyl_z(x, y, NUT_TOTAL_H - 10.0, NUT_TOTAL_H, 2.5) + cyl_z(
            x, y, NUT_TOTAL_H, NUT_TOTAL_H + 3.0, 5.5
        )
        parts.append(_placed(screw, f"m3_screw_{index + 1}", STEEL, drive))

    return Compound(children=parts, label=PART_NAME)


def _ring(z, length, od, bore):
    return cyl_z(0, 0, z, z + length, od) - cyl_z(0, 0, z - 1, z + length + 1, bore)


def _brass_nut():
    shoulder = NUT_TOTAL_H - NUT_FLANGE_T
    nut = _ring(0, shoulder, 10.5, 8) + _ring(shoulder, NUT_FLANGE_T, 22, 8)
    return subtract(nut, [cyl_z(x, y, shoulder - 1, NUT_TOTAL_H + 1, NUT_HOLE_D) for x, y in BOLTS])


def _printed(name):
    path = HERE / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"screw_clamp_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.make_part()


def _ref(shape, label, color):
    shape.label = label
    shape.color = Color(color)
    return shape


def _placed(shape, label, color, location):
    placed = location * shape
    return _ref(placed, label, color)
