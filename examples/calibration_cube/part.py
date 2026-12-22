"""20 mm calibration cube with raised axis labels.

Measure X, Y, Z with calipers after printing. Labels are embossed so they do
not change the measured faces' flatness much and need no supports.
"""

from build123d import Align, Axis, Box, Plane, Pos, Text, extrude

PART_NAME = "calibration_cube"


def make_part(size: float = 20.0, emboss: float = 0.6, font_size: float = 6.0, label: str = "MZ"):
    if size <= 0 or emboss <= 0 or font_size <= 0:
        raise ValueError("dimensions must be positive")
    half = size / 2
    cube = Pos(0, 0, half) * Box(size, size, size)
    center = (Align.CENTER, Align.CENTER)
    top = Plane.XY.offset(size)
    parts = [cube]
    parts.append(extrude(top * Text(label, font_size, align=center), amount=emboss))
    # Side labels: X on the +X face, Y on the +Y face.
    px = Plane(origin=(half, 0, half), x_dir=(0, 1, 0), z_dir=(1, 0, 0))
    py = Plane(origin=(0, half, half), x_dir=(-1, 0, 0), z_dir=(0, 1, 0))
    parts.append(extrude(px * Text("X", font_size * 1.3, align=center), amount=emboss))
    parts.append(extrude(py * Text("Y", font_size * 1.3, align=center), amount=emboss))
    result = parts[0]
    for extra in parts[1:]:
        result = result + extra
    return result
