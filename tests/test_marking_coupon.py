import importlib.util
from pathlib import Path

import pytest
from build123d import Align, Box, Pos, Text

from materialize.partid import check_code, parse_id

ROOT = Path(__file__).resolve().parents[1]
PART = ROOT / "examples" / "marking_coupon" / "part.py"


def _load():
    spec = importlib.util.spec_from_file_location("marking_coupon_part", PART)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


coupon = _load()


def _intersection_volume(body, other) -> float:
    shared = body.intersect(other)
    solids = shared.solids() if hasattr(shared, "solids") else shared
    return sum(solid.volume for solid in solids)


def _label_is_in_part(part, label) -> bool:
    vertices, triangles = label.tessellate(0.2)
    a, b, c = (vertices[index] for index in triangles[0])
    ux, uy, uz = b.X - a.X, b.Y - a.Y, b.Z - a.Z
    vx, vy, vz = c.X - a.X, c.Y - a.Y, c.Z - a.Z
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    length = max((nx * nx + ny * ny + nz * nz) ** 0.5, 1e-9)
    cx = (a.X + b.X + c.X) / 3
    cy = (a.Y + b.Y + c.Y) / 3
    cz = (a.Z + b.Z + c.Z) / 3
    step = 0.1 / length
    return part.is_inside((cx - nx * step, cy - ny * step, cz - nz * step)) or part.is_inside(
        (cx + nx * step, cy + ny * step, cz + nz * step)
    )


def test_coupon_is_text_only():
    source = PART.read_text()
    assert "zxing" not in source and "QR" not in source and "DataMatrix" not in source
    assert not hasattr(coupon, "CHECK_OPT_OUT")
    assert not hasattr(coupon, "WALL_THICKNESS")
    assert not hasattr(coupon, "MODULES")
    assert coupon.HEIGHTS == (3.0, 4.0, 5.0, 6.0)
    assert coupon.RAISED_DEPTHS == (0.4, 0.6)
    assert coupon.RECESSED_DEPTHS == (0.4, 0.6, 0.8)
    assert coupon.BASE_THICKNESS == 2.0
    assert coupon.LABEL_CAP == 3.0
    assert coupon.MIN_STROKE_CAP == 2.0


def test_print_spec_uses_outer_only_brim():
    assert coupon.print_spec().overrides == {"brim_type": "outer_only", "brim_width": "5"}


def test_sample_id_is_a_valid_part_id():
    parsed = parse_id(coupon.SAMPLE_ID)
    assert (parsed.code, parsed.rev, parsed.slice) == ("AB", "A", "8B5S2")
    assert coupon.SAMPLE_ID == f"AB-A-8B5S2{check_code('AB', 'A', '8B5S2')}"
    assert str(parsed) == coupon.SAMPLE_ID
    # Confusable glyph pairs the coupon is meant to test at small sizes.
    assert set("8B5S2") <= set(coupon.SAMPLE_ID)
    # OCR reads the whole serial, including the PART-REV prefix.
    assert coupon.SAMPLE_ID.startswith("AB-A-")
    assert parse_id(coupon.SAMPLE_ID.lower()) == parsed
    with pytest.raises(ValueError, match="sample_id"):
        coupon.make_part(sample_id="AB-A-8B5S2I")
    with pytest.raises(ValueError, match="base_thickness"):
        coupon.make_part(base_thickness=1.5)


def test_font_cap_ratio():
    size = 10 / coupon.CAP_RATIO
    cap = Text("H", size, font_path=coupon.FONT, align=(Align.MIN, Align.MIN)).bounding_box().size.Y
    assert cap == pytest.approx(coupon.CAP_RATIO * size, rel=0.01)


def test_blocks_use_the_full_serial_and_label_every_cell():
    raised_cells, raised_labels, width, height = coupon._text_block(False, coupon.SAMPLE_ID)
    assert len(raised_cells) == 4 * 2
    assert len(raised_labels) == 4 + 2 + 1
    pitch = coupon._width(coupon.SAMPLE_ID, max(coupon.HEIGHTS)) + coupon.GAP
    assert width == pytest.approx(coupon._width("0", coupon.LABEL_CAP) + coupon.GAP + 2 * pitch)
    assert height < 40

    recessed_cells, recessed_labels, rec_width, rec_height = coupon._text_block(True, coupon.SAMPLE_ID)
    assert len(recessed_cells) == 4 * 3
    assert len(recessed_labels) == 4 + 3 + 1
    assert rec_width == pytest.approx(coupon._width("0", coupon.LABEL_CAP) + coupon.GAP + 3 * pitch)
    assert rec_width > width
    assert rec_height == pytest.approx(height)


def test_recessed_labels_are_fused_after_cut():
    cells, labels, width, height = coupon._text_block(True, coupon.SAMPLE_ID)
    base = Pos((width + 4) / 2, (height + 4) / 2, coupon.BASE_THICKNESS / 2) * Box(
        width + 4, height + 4, coupon.BASE_THICKNESS
    )
    solid = coupon._single(base.cut(*cells).fuse(*labels))
    for label in labels:
        assert _intersection_volume(solid, label) > 0.5 * label.volume


def test_two_mm_strokes_meet_the_line_width():
    """After thickening, 2 mm strokes stay at the same cap and exceed a 0.42 mm line."""
    from PIL import Image, ImageDraw
    from build123d import Compound, Face

    raw_glyphs = Text(
        coupon.SAMPLE_ID,
        coupon.MIN_STROKE_CAP / coupon.CAP_RATIO,
        font_path=coupon.FONT,
        align=(Align.MIN, Align.MIN),
    ).faces()
    thick = coupon._text(coupon.SAMPLE_ID, coupon.MIN_STROKE_CAP)
    unthick = Compound(
        [Face(coupon._outline(g.outer_wire()), [coupon._outline(w) for w in g.inner_wires()]) for g in raw_glyphs]
    )
    assert thick.bounding_box().size.Y == pytest.approx(unthick.bounding_box().size.Y, abs=0.02)

    def medial_min(shape):
        pitch = 0.01
        box = shape.bounding_box()
        pad = 0.3
        xs = __import__("numpy").arange(box.min.X - pad, box.max.X + pad, pitch)
        ys = __import__("numpy").arange(box.min.Y - pad, box.max.Y + pad, pitch)
        image = Image.new("L", (len(xs), len(ys)), 0)
        draw = ImageDraw.Draw(image)

        def poly(wire):
            points = []
            for edge in wire.order_edges():
                count = max(2, int(__import__("math").ceil(edge.length / pitch)))
                for i in range(count):
                    point = edge.position_at(i / count)
                    points.append(((point.X - (box.min.X - pad)) / pitch, (point.Y - (box.min.Y - pad)) / pitch))
            return points

        for face in shape.faces():
            draw.polygon(poly(face.outer_wire()), fill=255)
            for hole in face.inner_wires():
                draw.polygon(poly(hole), fill=0)
        ink = __import__("numpy").array(image) > 0
        dist = __import__("scipy.ndimage", fromlist=["distance_transform_edt"]).distance_transform_edt(ink) * pitch
        peak = __import__("scipy.ndimage", fromlist=["maximum_filter"]).maximum_filter(dist, size=5)
        widths = 2 * dist[(dist >= peak - 1e-12) & (dist > 2 * pitch)]
        return float(widths.min())

    try:
        import scipy.ndimage  # noqa: F401
    except ImportError:
        pytest.skip("scipy is optional for this stroke-width check")
    assert medial_min(unthick) < 0.42
    assert medial_min(thick) >= 0.48


def test_text_only_footprint():
    plate_x, y, frames = coupon._coupon_layout(coupon.SAMPLE_ID)
    assert len(frames) == 2
    # Top face only: base plus the taller raised relief or label.
    assert plate_x < 200 and y < 80


@pytest.mark.slow
def test_full_coupon_is_one_printable_solid():
    part = coupon.make_part()
    assert len(part.solids()) == 1
    size = part.bounding_box().size
    plate_x, y, _frames = coupon._coupon_layout(coupon.SAMPLE_ID)
    assert size.X == pytest.approx(plate_x, abs=0.05)
    assert size.Y == pytest.approx(y, abs=0.05)
    assert size.Z == pytest.approx(coupon.BASE_THICKNESS + max(coupon.RAISED_DEPTHS), abs=0.05)
    assert part.volume > 0
    labels = coupon.placed_labels()
    # Raised: 4 row + 2 depth + title; recessed: 4 row + 3 depth + title.
    assert len(labels) == 7 + 8
    for label in labels:
        assert _label_is_in_part(part, label)
