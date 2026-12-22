"""Solid checks and the flat-plate profile.

A plate, for this phase, is one solid of constant thickness: two parallel
planar faces the stock thickness apart, and every other face a wall extruded
along that axis (a plane or a cylinder). A bend, a draft, or a pocket fails
that test. The section at mid-thickness is the DXF profile.
"""

import math
from dataclasses import dataclass

from build123d import GeomType, Plane, Vector, section
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.ShapeAnalysis import ShapeAnalysis_Shell
from OCP.TopAbs import TopAbs_SHELL
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS

from materialize.manufacture.errors import ManufactureError
from materialize.manufacture.rules import Rules

# Volume and area may disagree by this much on a real extrusion and still be
# the same prism. A pocket misses by orders more.
_PRISM_RTOL = 1e-4
_PRISM_ATOL = 1e-2


@dataclass(frozen=True)
class CircleContour:
    center: tuple[float, float]
    radius: float
    edge_distance_mm: float


@dataclass(frozen=True)
class PolyContour:
    """Closed contour. Each vertex is (x, y, bulge) for the segment that leaves it."""

    vertices: tuple[tuple[float, float, float], ...]
    edge_distance_mm: float


@dataclass(frozen=True)
class PlateProfile:
    thickness_mm: float
    outer: CircleContour | PolyContour
    holes: tuple[CircleContour, ...]
    cutouts: tuple[PolyContour, ...]


def require_one_solid(part):
    """Return the only solid, and only when it is closed and valid."""
    solids = list(part.solids())
    if len(solids) != 1:
        raise ManufactureError(f"expected one solid, found {len(solids)}")
    solid = solids[0]
    if not _closed_and_valid(solid):
        raise ManufactureError("part is not a single closed, valid solid")
    return solid


def geometry_summary(solid) -> dict:
    box = solid.bounding_box()
    return {
        "solids": 1,
        "volume_mm3": round(float(solid.volume), 6),
        "bounding_box_mm": {
            "min": [_round(box.min.X), _round(box.min.Y), _round(box.min.Z)],
            "max": [_round(box.max.X), _round(box.max.Y), _round(box.max.Z)],
        },
    }


def same_measure(source, imported, label: str) -> None:
    """Reject a STEP round-trip whose volume or box moved."""
    if abs(float(source.volume) - float(imported.volume)) > max(1e-3, 1e-4 * abs(float(source.volume))):
        raise ManufactureError(f"{label} volume changed on STEP round-trip")
    left = source.bounding_box()
    right = imported.bounding_box()
    for actual, expected in (
        (left.min.X, right.min.X),
        (left.min.Y, right.min.Y),
        (left.min.Z, right.min.Z),
        (left.max.X, right.max.X),
        (left.max.Y, right.max.Y),
        (left.max.Z, right.max.Z),
    ):
        if abs(float(actual) - float(expected)) > 1e-4:
            raise ManufactureError(f"{label} bounding box changed on STEP round-trip")


def analyze_plate(part, stock_thickness_mm: float, rules: Rules) -> tuple[object, PlateProfile]:
    """Return the solid and its mid-plane profile, or reject a non-plate."""
    solid = require_one_solid(part)
    plate_rules = rules.plate_cutting
    align = math.cos(math.radians(plate_rules.max_wall_tilt_deg))
    tilt_sin = math.sin(math.radians(plate_rules.max_wall_tilt_deg))
    caps = _cap_pair(solid, stock_thickness_mm, plate_rules.thickness_tolerance_mm, align)
    axis = _stable_axis(caps[0].normal_at())
    _require_extruded_walls(solid, axis, align, tilt_sin)

    signed = (caps[1].center() - caps[0].center()).dot(axis)
    mid = caps[0].center() + axis * (signed / 2.0)
    plane = Plane(origin=(mid.X, mid.Y, mid.Z), z_dir=(axis.X, axis.Y, axis.Z))
    try:
        sketch = section(solid, plane)
    except Exception as exc:
        raise ManufactureError(_not_a_plate("the mid-plane section failed")) from exc
    if sketch is None:
        raise ManufactureError(_not_a_plate("the mid-plane section is empty"))
    faces = list(sketch.faces())
    if len(faces) != 1:
        raise ManufactureError(
            _not_a_plate(f"the mid-plane section has {len(faces)} profiles, expected one")
        )
    face = faces[0]
    measured = abs(signed)
    expected = float(face.area) * measured
    if abs(float(solid.volume) - expected) > max(_PRISM_ATOL, _PRISM_RTOL * abs(expected)):
        raise ManufactureError(
            _not_a_plate("the volume is not the section area times the stock thickness")
        )
    for cap in caps:
        if abs(float(cap.area) - float(face.area)) > max(_PRISM_ATOL, _PRISM_RTOL * float(face.area)):
            raise ManufactureError(_not_a_plate("the top and bottom do not match the mid-plane profile"))

    x_dir, y_dir = _basis(axis)
    outer_wire = face.outer_wire()
    holes = []
    cutouts = []
    for wire in face.inner_wires():
        distance = float(wire.distance_to(outer_wire))
        contour = _contour_from_wire(wire, x_dir, y_dir, distance)
        if isinstance(contour, CircleContour):
            holes.append(contour)
        else:
            cutouts.append(contour)
    holes.sort(key=lambda item: (item.center[0], item.center[1], item.radius))
    cutouts.sort(key=lambda item: item.vertices)
    profile = PlateProfile(
        thickness_mm=measured,
        outer=_contour_from_wire(outer_wire, x_dir, y_dir, 0.0),
        holes=tuple(holes),
        cutouts=tuple(cutouts),
    )
    return solid, profile


def _cap_pair(solid, thickness: float, tolerance: float, align: float):
    planar = [face for face in solid.faces() if face.geom_type == GeomType.PLANE]
    best = None
    for index, left in enumerate(planar):
        normal = left.normal_at()
        for right in planar[index + 1 :]:
            if normal.dot(right.normal_at()) > -align:
                continue
            distance = abs((right.center() - left.center()).dot(normal))
            if abs(distance - thickness) > tolerance:
                continue
            score = min(float(left.area), float(right.area))
            if best is None or score > best[0]:
                best = (score, left, right)
    if best is None:
        raise ManufactureError(
            _not_a_plate(
                f"no parallel faces {thickness:.3f} mm apart (tolerance {tolerance:.3f} mm)"
            )
        )
    return best[1], best[2]


def _require_extruded_walls(solid, axis: Vector, align: float, tilt_sin: float) -> None:
    caps = 0
    for face in solid.faces():
        kind = face.geom_type
        if kind == GeomType.PLANE:
            dot = abs(face.normal_at().dot(axis))
            if dot >= align:
                caps += 1
            elif dot <= tilt_sin:
                continue
            else:
                raise ManufactureError(_not_a_plate("a side wall is tilted"))
        elif kind == GeomType.CYLINDER:
            rotation = face.axis_of_rotation
            direction = None if rotation is None else rotation.direction
            if direction is None or abs(direction.dot(axis)) < align:
                raise ManufactureError(
                    _not_a_plate("a cylindrical face does not run through the thickness")
                )
        else:
            raise ManufactureError(_not_a_plate(f"a {kind.name.lower()} face is not an extruded wall"))
    if caps != 2:
        raise ManufactureError(
            _not_a_plate(f"found {caps} faces normal to the thickness, expected the top and bottom only")
        )


def _contour_from_wire(wire, x_dir: Vector, y_dir: Vector, distance: float) -> CircleContour | PolyContour:
    edges = list(wire.order_edges())
    if len(edges) == 1 and edges[0].geom_type == GeomType.CIRCLE and _is_full_circle(edges[0]):
        center = edges[0].arc_center
        return CircleContour(
            center=(_round(center.dot(x_dir)), _round(center.dot(y_dir))),
            radius=_round(float(edges[0].radius)),
            edge_distance_mm=_round(distance),
        )
    vertices = []
    for edge in edges:
        start = edge.position_at(0)
        bulge = 0.0
        if edge.geom_type == GeomType.CIRCLE:
            bulge = _bulge(edge, x_dir, y_dir)
        elif edge.geom_type != GeomType.LINE:
            raise ManufactureError(
                _not_a_plate(f"a profile edge is a {edge.geom_type.name.lower()}, not a line or arc")
            )
        vertices.append((_round(start.dot(x_dir)), _round(start.dot(y_dir)), _round(bulge)))
    if len(vertices) < 3:
        raise ManufactureError(_not_a_plate("a profile contour has fewer than 3 vertices"))
    vertices = _rotate_start(vertices)
    return PolyContour(vertices=tuple(vertices), edge_distance_mm=_round(distance))


def _is_full_circle(edge) -> bool:
    radius = float(edge.radius)
    if radius <= 0:
        return False
    return abs(float(edge.length) - 2.0 * math.pi * radius) < 1e-3 or bool(edge.is_closed)


def _bulge(edge, x_dir: Vector, y_dir: Vector) -> float:
    """DXF bulge of a circular arc. Positive bulge is counterclockwise."""
    radius = float(edge.radius)
    if radius < 1e-9:
        return 0.0
    start = _xy(edge.position_at(0), x_dir, y_dir)
    end = _xy(edge.position_at(1), x_dir, y_dir)
    mid = _xy(edge.position_at(0.5), x_dir, y_dir)
    chord_x = end[0] - start[0]
    chord_y = end[1] - start[1]
    # The midpoint's side of the directed chord is the arc direction.
    cross = chord_x * (mid[1] - start[1]) - chord_y * (mid[0] - start[0])
    sweep = float(edge.length) / radius
    if cross < 0:
        sweep = -sweep
    return math.tan(sweep / 4.0)


def _rotate_start(vertices: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    index = min(range(len(vertices)), key=lambda item: (vertices[item][0], vertices[item][1]))
    return vertices[index:] + vertices[:index]


def _xy(point, x_dir: Vector, y_dir: Vector) -> tuple[float, float]:
    return (point.dot(x_dir), point.dot(y_dir))


def _basis(axis: Vector) -> tuple[Vector, Vector]:
    """Right-handed axes in the plate plane. A Z-up plate keeps model XY."""
    if abs(axis.Z) >= 0.9:
        return Vector(1, 0, 0), Vector(0, 1, 0)
    reference = Vector(0, 0, 1)
    x_dir = axis.cross(reference)
    if x_dir.length < 1e-8:
        x_dir = axis.cross(Vector(1, 0, 0))
    x_dir = x_dir.normalized()
    y_dir = axis.cross(x_dir).normalized()
    return x_dir, y_dir


def _stable_axis(normal: Vector) -> Vector:
    axis = normal.normalized()
    for reference in (Vector(0, 0, 1), Vector(0, 1, 0), Vector(1, 0, 0)):
        if abs(axis.dot(reference)) > 0.5:
            if axis.dot(reference) < 0:
                return -axis
            return axis
    return axis


def _closed_and_valid(solid) -> bool:
    analyzer = BRepCheck_Analyzer(solid.wrapped, True)
    if not analyzer.IsValid():
        return False
    explorer = TopExp_Explorer(solid.wrapped, TopAbs_SHELL)
    shells = 0
    while explorer.More():
        shell = TopoDS.Shell(explorer.Current())
        analysis = ShapeAnalysis_Shell()
        analysis.LoadShells(shell)
        if analysis.HasFreeEdges():
            return False
        shells += 1
        explorer.Next()
    return shells >= 1


def _not_a_plate(detail: str) -> str:
    return (
        f"{detail}. Part is not a constant-thickness extruded plate. "
        "Bent sheet metal is out of scope."
    )


def _round(value: float) -> float:
    rounded = round(float(value), 6)
    if abs(rounded) < 5e-7:
        return 0.0
    return rounded
