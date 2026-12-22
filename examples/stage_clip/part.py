"""A small rail clip.

Original geometry for the first print loop. It is not derived from OpenFlexure.
OpenFlexure-derived designs in this repo, when they arrive, stay under CERN-OHL-S.
"""

from build123d import Box, Pos

PART_NAME = "stage_clip"


def make_part(length: float = 18.0, width: float = 8.0, height: float = 6.0, wall: float = 2.0, slot: float = 1.6):
    """A bar with a slot open on the bottom so it can sit on a rail."""
    if min(length, width, height, wall, slot) <= 0:
        raise ValueError("dimensions must be positive")
    if wall >= height or slot >= width:
        raise ValueError("slot and wall must leave material")
    body = Box(length, width, height)
    over = 1.0
    cut_top = height / 2 - wall
    cut_bottom = -height / 2 - over
    cut = Pos(0, 0, (cut_top + cut_bottom) / 2) * Box(length + 2, slot, cut_top - cut_bottom)
    return body - cut
