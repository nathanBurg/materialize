"""Camera Module 3 sitting on the printed cam3_mount, for the viewer.

The mount is the printable part from examples/cam3_mount. The board, lens,
and connector are reference solids so the stack can be checked in the
browser. They are not sliced.

Board outline and hole pattern follow the Camera Module 3 mechanical drawing
(RP-008153-DS): PCB 25 x 23.862 mm, four holes on a 21 x 12.5 mm pattern,
2.0 mm from the top and side edges. The lens and connector are simplified.
"""

import importlib.util
import math
from pathlib import Path

from build123d import Box, Color, Compound, Cylinder, Location, Plane, Pos, Rot, Vector

PART_NAME = "cam3_rig"

BOARD_T = 1.0
LENS_D = 8.5
LENS_H = 4.2
CONNECTOR_L = 8.0
CONNECTOR_W = 3.0
CONNECTOR_T = 1.2


def make_assembly(
    tilt_deg: float = 30.0,
    base_t: float = 3.0,
    standoff_h: float = 3.0,
    min_wedge: float = 2.0,
    board_t: float = BOARD_T,
):
    mount_mod = _load_mount()
    mount = mount_mod.make_part(
        tilt_deg=tilt_deg,
        base_t=base_t,
        standoff_h=standoff_h,
        min_wedge=min_wedge,
    )
    mount.label = "cam3_mount"
    mount.color = Color("#e08a3c")

    frame = _board_frame(mount_mod, tilt_deg, base_t, standoff_h, min_wedge, board_t)
    board = _board(mount_mod, board_t)
    board.label = "camera_board"
    board.color = Color("#161616")
    board.location = frame

    lens = frame * Pos(0, 0, board_t / 2 + LENS_H / 2) * _lens()
    lens.label = "lens"
    lens.color = Color("#1c334d")

    connector = frame * Pos(0, mount_mod.BOARD_H / 2 - CONNECTOR_W / 2 - 0.6, board_t / 2 + CONNECTOR_T / 2) * Box(
        CONNECTOR_L, CONNECTOR_W, CONNECTOR_T
    )
    connector.label = "connector"
    connector.color = Color("#c8c4bc")

    return Compound(children=[mount, board, lens, connector], label=PART_NAME)


def _board_frame(mount_mod, tilt_deg, base_t, standoff_h, min_wedge, board_t):
    """Placement that sits the board on the standoffs, holes over the pilots.

    The mount stores hole positions as face * Pos(x, -y_board, 0). A 180 degree
    yaw maps board +Y onto that -Y and flips X. The hole pattern is symmetric
    in X, so the pilots and the board holes still meet.
    """
    angle = math.radians(tilt_deg)
    face_len = mount_mod.BOARD_H + 6.0
    ly = face_len * math.cos(angle)
    rise = face_len * math.sin(angle)
    normal = Vector(0, math.sin(angle), math.cos(angle))
    center = Vector(0, ly / 2, base_t + min_wedge + rise / 2)
    face = Plane(origin=center, x_dir=(1, 0, 0), z_dir=normal)
    return Location(face) * Pos(0, 0, standoff_h + board_t / 2) * Rot(0, 0, 180)


def _board(mount_mod, board_t):
    board = Box(mount_mod.BOARD_W, mount_mod.BOARD_H, board_t)
    top = mount_mod.BOARD_H / 2
    hole_ys = [top - mount_mod.HOLE_FROM_TOP, top - mount_mod.HOLE_FROM_TOP - mount_mod.HOLE_DY]
    for y in hole_ys:
        for x in (-mount_mod.HOLE_DX / 2, mount_mod.HOLE_DX / 2):
            board = board - Pos(x, y, 0) * Cylinder(1.15, board_t + 2)
    return board


def _lens():
    barrel = Cylinder(LENS_D / 2, LENS_H)
    glass = Pos(0, 0, LENS_H / 2 - 0.35) * Cylinder(LENS_D / 2 - 1.3, 0.7)
    return barrel + glass


def _load_mount():
    path = Path(__file__).resolve().parents[1] / "cam3_mount" / "part.py"
    spec = importlib.util.spec_from_file_location("cam3_mount_part", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
