"""Spring clip that holds a 75 x 25 mm glass slide on a microscope stage.

Original geometry in the style of OpenFlexure sample clips, not copied from
them. An M3 screw goes through the boss into the stage. The arm is a thin
flexure that bends up as the slide slides under the nub. Prints flat with no
supports (it is modeled upside down, flat face on the bed). PLA is fine for light preload; PETG keeps its spring longer.
"""

from build123d import Box, Cylinder, Pos, Rot

PART_NAME = "slide_clip"


def make_part(
    boss_d: float = 10.0,
    boss_h: float = 5.0,
    screw_d: float = 3.3,
    arm_len: float = 24.0,
    arm_w: float = 6.0,
    arm_t: float = 1.2,
    slide_t: float = 1.0,
    preload: float = 0.3,
    nub_len: float = 3.0,
):
    if min(boss_d, boss_h, arm_len, arm_w, arm_t, slide_t) <= 0:
        raise ValueError("dimensions must be positive")
    if screw_d >= boss_d - 2:
        raise ValueError("screw hole leaves too little wall")
    boss = Pos(0, 0, boss_h / 2) * Cylinder(boss_d / 2, boss_h)
    arm_z = boss_h - arm_t / 2
    arm = Pos(arm_len / 2, 0, arm_z) * Box(arm_len, arm_w, arm_t)
    nub_bottom = slide_t - preload
    nub_h = boss_h - arm_t - nub_bottom
    nub = Pos(arm_len - nub_len / 2, 0, nub_bottom + nub_h / 2) * Box(nub_len, arm_w, nub_h)
    hole = Pos(0, 0, boss_h / 2) * Cylinder(screw_d / 2, boss_h + 2)
    clip = boss + arm + nub - hole
    return Pos(0, 0, boss_h) * Rot(180, 0, 0) * clip
