"""Part-marking coupon for the P1S (PLA, 0.4 mm nozzle). It calibrates the tool.

Print it once, photograph it from above, and read off the smallest cap height
and depth whose full serial stays legible to OCR. Every cell is the complete
sample ID and is labeled with the value it varies. The mark is dark where
there is relief: raised for emboss, recessed for deboss. One filament only;
there is no side wall and no 2D code.

Slice it with MATERIALIZE_PRINTER=p1s.

Layout (x is the long side, +y is the back):

    top face, raised text      rows: cap height 3 4 5 6 mm, columns: height above face 0.4 0.6 mm
    top face, recessed text    same rows, columns: depth below face 0.4 0.6 0.8 mm

Text is a full sample ID, set in a bold sans font (a bundled DejaVu Sans Bold
subset, so the result does not depend on the host). It holds glyph pairs that
look alike at small sizes (8 B, 5 S, 2). The smallest samples and the labels
have a 3 mm cap height. The ID is a format
sample for part AB, revision A. Its check character comes from
materialize.partid (Verhoeff-30).
"""

import math
from pathlib import Path

from build123d import Align, Box, Compound, Face, Location, Plane, Pos, Text, Wire, extrude, offset

from materialize.partid import ALPHABET, check_code, parse_id
from materialize.print_spec import PrintSpec

PART_NAME = "marking_coupon"
PART_REV = "A"
TARGET_PRINTER = "p1s"

# Confusable pairs at small sizes: 8/B, 5/S, and 2.
SAMPLE_SLICE = "8B5S2"
SAMPLE_ID = f"AB-A-{SAMPLE_SLICE}{check_code('AB', 'A', SAMPLE_SLICE)}"

HEIGHTS = (3.0, 4.0, 5.0, 6.0)
RAISED_DEPTHS = (0.4, 0.6)
RECESSED_DEPTHS = (0.4, 0.6, 0.8)

FONT = str(Path(__file__).with_name("DejaVuSans-Bold-subset.ttf"))
CAP_RATIO = 0.729  # cap height divided by font size for DejaVu Sans Bold
LABEL_CAP = 3.0
LABEL_RELIEF = 0.4
GAP = 2.0
MARGIN = 3.0
BASE_THICKNESS = 2.0
# 2 mm Bold strokes are 0.30 to 0.41 mm, below the 0.42 mm line width. Offset
# then scale back to the same cap so a 2 mm row still has a 2 mm cap.
MIN_STROKE_CAP = 2.0
STROKE_OFFSET = 0.12
SEGMENT = 0.35  # glyph outline segment length, mm
OVERLAP = 0.2  # relief solids start this far inside the face so unions are clean

Solids = list


def print_spec(**_params) -> PrintSpec:
    # The P1S standard profile's auto_brim emitted no brim on this 196 x 74 mm plate.
    return PrintSpec(overrides={"brim_type": "outer_only", "brim_width": "5"})


def _relief(faces, height: float, recessed: bool):
    """Extrude flat faces on the XY plane up by `height`, or down into the face."""
    if recessed:
        return extrude(Pos(0, 0, OVERLAP) * faces, amount=-(height + OVERLAP))
    return extrude(faces, amount=height)


def _outline(wire) -> Wire:
    """Replace a glyph's Bezier edges with short straight segments.

    The mesh export subdivides every curve finely. Polygons keep the model
    small, and 0.35 mm segments stay within about 0.02 mm of the glyph.
    """
    points = []
    for edge in wire.order_edges():
        count = max(2, math.ceil(edge.length / SEGMENT))
        points.extend(edge.position_at(i / count) for i in range(count))
    return Wire.make_polygon(points, close=True)


def _thicken_strokes(shape) -> Compound:
    """Grow stroke width, then scale back so the cap height is unchanged."""
    box = shape.bounding_box()
    grown = Compound(list(offset(shape, amount=STROKE_OFFSET).faces()))
    grown_box = grown.bounding_box()
    factor = box.size.Y / grown_box.size.Y
    grown = grown.moved(Location((-grown_box.min.X, -grown_box.min.Y, 0))).scale(factor)
    return grown.moved(Location((box.min.X, box.min.Y, 0)))


def _text(string: str, cap: float) -> Compound:
    glyphs = Text(string, cap / CAP_RATIO, font_path=FONT, align=(Align.MIN, Align.MIN)).faces()
    faces = Compound([Face(_outline(g.outer_wire()), [_outline(w) for w in g.inner_wires()]) for g in glyphs])
    if abs(cap - MIN_STROKE_CAP) <= 1e-9:
        faces = _thicken_strokes(faces)
    return faces


def _width(string: str, cap: float) -> float:
    return _text(string, cap).bounding_box().size.X


def _label(u: float, v: float, string: str, solids: Solids) -> None:
    solids.append(_relief(Pos(u, v, 0) * _text(string, LABEL_CAP), LABEL_RELIEF, False))


def _text_block(recessed: bool, string: str) -> tuple[Solids, Solids, float, float]:
    """Rows are cap heights, columns are depths. Returns cells, labels, and the block size."""
    depths = RECESSED_DEPTHS if recessed else RAISED_DEPTHS
    cells: Solids = []
    labels: Solids = []
    pitch = _width(string, max(HEIGHTS)) + GAP
    left = _width("0", LABEL_CAP) + GAP
    row = 0.0
    for cap in HEIGHTS:
        _label(0, row, f"{cap:g}", labels)
        for index, depth in enumerate(depths):
            face = Pos(left + index * pitch, row, 0) * _text(string, cap)
            cells.append(_relief(face, depth, recessed))
        row += cap + GAP
    for index, depth in enumerate(depths):
        _label(left + index * pitch, row, f"{depth:g}", labels)
    row += LABEL_CAP + GAP
    title = "RECESSED" if recessed else "RAISED"
    kind = "DEPTH" if recessed else "RELIEF"
    _label(0, row, f"{title} TEXT  ROW CAP MM  COL {kind} MM", labels)
    return cells, labels, left + len(depths) * pitch, row + LABEL_CAP


def _place(solids: Solids, plane: Plane) -> list:
    return [solid.moved(plane.location) for solid in solids]


def _single(shape):
    solids = shape.solids()
    if len(solids) != 1:
        raise ValueError(f"expected one solid, got {len(solids)}")
    return solids[0]


def _coupon_layout(sample_id: str, base_thickness: float = BASE_THICKNESS):
    """Place the two top-face blocks. Shared by make_part and placed_labels."""
    edge = MARGIN / 2
    items = [
        (False, _text_block(False, sample_id)),
        (True, _text_block(True, sample_id)),
    ]
    plate_x = max(width for _recessed, (_cells, _labels, width, _height) in items) + MARGIN
    frames = []
    y = 0.0
    for recessed, (cells, labels, _width, height) in items:
        length = height + MARGIN
        origin = (edge, y + edge, base_thickness)
        frames.append((recessed, cells, labels, origin, length))
        y += length
    return plate_x, y, frames


def make_part(sample_id: str = SAMPLE_ID, base_thickness: float = BASE_THICKNESS):
    try:
        parse_id(sample_id)
    except ValueError as exc:
        raise ValueError(f"sample_id must be a valid PART-REV-SLICECHK over {ALPHABET}") from exc
    if base_thickness < 2.0:
        raise ValueError("base_thickness must be at least 2 mm so 0.8 mm recesses keep a floor")
    plate_x, y, frames = _coupon_layout(sample_id, base_thickness)
    # One base: cut recessed cells first, then fuse raised cells and all labels
    # so the recessed labels are not discarded.
    base = Pos(plate_x / 2, y / 2, base_thickness / 2) * Box(plate_x, y, base_thickness)
    raised = []
    recessed_cells = []
    labels = []
    for recessed, cells, block_labels, origin, _length in frames:
        plane = Plane(origin=origin)
        placed_labels = _place(block_labels, plane)
        labels.extend(placed_labels)
        if recessed:
            recessed_cells.extend(_place(cells, plane))
        else:
            raised.extend(_place(cells, plane))
    return _single(base.cut(*recessed_cells).fuse(*raised, *labels))


def placed_labels(sample_id: str = SAMPLE_ID, base_thickness: float = BASE_THICKNESS) -> list:
    """World-space label solids in the same places make_part puts them."""
    parse_id(sample_id)
    _plate_x, _y, frames = _coupon_layout(sample_id, base_thickness)
    labels = []
    for _recessed, _cells, block_labels, origin, _length in frames:
        labels.extend(_place(block_labels, Plane(origin=origin)))
    return labels
