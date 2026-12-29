"""Olive planter with a removable twist valve seated on the rim."""

import importlib.util
from pathlib import Path

from build123d import Color, Compound, Pos, Rot

HERE = Path(__file__).resolve().parent


def _load(name):
    path = HERE / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"olive_planter_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tray = _load("olive_drip_tray")
pot = _load("olive_pot")
body = _load("irrigation_valve_body")
cap = _load("irrigation_valve_cap")
mount = _load("irrigation").mount

PART_NAME = "olive_planter"
TARGET_PRINTER = "p1s"
PART_NAMES = [tray.PART_NAME, pot.PART_NAME, body.PART_NAME, cap.PART_NAME]


def _valve(turns=0):
    housing = body.make_part()
    housing.label = body.PART_NAME
    housing.color = Color("#254659")
    knob = Pos(Z=36 + 3 * turns) * Rot(Z=360 * turns) * Rot(X=180) * cap.make_part()
    knob.label = cap.PART_NAME
    knob.color = Color("#e6a640")
    return Compound(children=[housing, knob], label="irrigation_valve")


def make_assembly():
    base = tray.make_part()
    base.label = tray.PART_NAME
    base.color = Color("#526861")
    vessel = Pos(Z=tray.SEAT) * pot.make_part()
    vessel.label = pot.PART_NAME
    vessel.color = Color("#b86c49")
    location = mount(pot.RIM, tray.SEAT + pot.HEIGHT)
    fittings = [location * child for child in _valve().children]
    return Compound(children=[base, vessel, *fittings], label=PART_NAME)
