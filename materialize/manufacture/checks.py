"""Generic sanity checks. Every finding is a warning, not a rejection.

A check that raises is reported as ``check.failed`` and does not stop the
STEP or DXF from being written. The numbers come from rules.toml.

Still not measured, on purpose:

TODO(phase 2): internal corners that are not vertical about +Z. The spindle
axis is +Z, which is how these parts are modeled. An arbitrary setup is a
later input, not something to infer from the bounding box.

TODO(phase 2): thin regions that are not a pair of parallel planar faces or
a pair of coaxial cylinders. Drafted ribs, freeform surfaces, and a wall
whose closest points land in a hole need a thickness sample that is easy
to get wrong.

TODO: ``threaded`` callouts (an external thread, or a thread cut in a later
operation) are not matched to a boss. A ``tapped`` metric callout is: a
missing tap-drill hole warns. Any other tapped callout warns as unchecked
instead of being guessed from the name.
"""

import math
import re
from dataclasses import dataclass

from build123d import Convexity, GeomType, Vector

from materialize.manufacture.geometry import CircleContour, PlateProfile, PolyContour
from materialize.manufacture.rules import Rules
from materialize.manufacture.spec import ProcessSpec

# Faces closer than this are touching. It is numerical contact, not a wall.
# A real wall thinner than the old 0.05 mm feature-noise floor still warns.
_CONTACT_MM = 1e-4
# Shorter than this, a vertical edge is boolean debris rather than a corner.
_NOISE_MM = 0.05
_Z = Vector(0, 0, 1)
# A cylindrical face that turns half a circle or more is a hole or a slot end,
# not a corner the tool failed to radius.
_CORNER_SPAN = math.pi - 1e-3
# A hole, possibly split into two faces by a seam, covers more than this.
_HOLE_SPAN = math.pi * 1.5
# How far a modeled hole may sit from the tap drill and still count as that hole.
_TAP_MATCH_MM = 0.15
_THREAD_RE = re.compile(
    r"^M\s*(\d+(?:\.\d+)?)\s*(?:[x×\-]\s*(\d+(?:\.\d+)?))?$",
    re.IGNORECASE,
)
# ISO metric coarse pitch, used when the callout is "M3" and not "M3x0.5".
_COARSE_PITCH_MM = {
    1.6: 0.35,
    2.0: 0.4,
    2.5: 0.45,
    3.0: 0.5,
    4.0: 0.7,
    5.0: 0.8,
    6.0: 1.0,
    8.0: 1.25,
    10.0: 1.5,
    12.0: 1.75,
    14.0: 2.0,
    16.0: 2.0,
    18.0: 2.5,
    20.0: 2.5,
    24.0: 3.0,
    30.0: 3.5,
}


@dataclass(frozen=True)
class CheckWarning:
    code: str
    message: str
    detail: dict

    def to_json(self) -> dict:
        body = {"code": self.code, "message": self.message}
        for key in sorted(self.detail):
            body[key] = self.detail[key]
        return body


def check_plate(profile: PlateProfile, spec: ProcessSpec, rules: Rules) -> tuple[CheckWarning, ...]:
    limits = rules.plate_cutting
    diameter_limit = _feature_limit(
        limits.min_hole_diameter_mm,
        limits.min_hole_diameter_over_thickness,
        spec.stock_thickness_mm,
    )
    edge_limit = max(
        limits.min_hole_to_edge_mm,
        spec.stock_thickness_mm * limits.min_hole_to_edge_over_thickness,
    )
    warnings = []
    for hole in profile.holes:
        diameter = hole.radius * 2.0
        if diameter + 1e-9 < diameter_limit:
            warnings.append(
                CheckWarning(
                    code="plate.hole_diameter",
                    message=(
                        f"hole diameter {diameter:.3f} mm is below {diameter_limit:.3f} mm "
                        f"for {spec.stock_thickness_mm:.3f} mm stock"
                    ),
                    detail={
                        "diameter_mm": _num(diameter),
                        "limit_mm": _num(diameter_limit),
                        "center_mm": [hole.center[0], hole.center[1]],
                    },
                )
            )
        _edge_warning(warnings, "plate.hole_to_edge", "hole", hole, edge_limit)
    for cutout in profile.cutouts:
        _edge_warning(warnings, "plate.cutout_to_edge", "cutout", cutout, edge_limit)
        _slot_warning(warnings, cutout, diameter_limit, spec.stock_thickness_mm)
    warnings.extend(_thread_warnings(spec, [hole.radius * 2.0 for hole in profile.holes]))
    return tuple(sorted(warnings, key=lambda item: (item.code, item.message)))


def check_cnc(solid, spec: ProcessSpec, rules: Rules) -> tuple[CheckWarning, ...]:
    limits = rules.cnc_milling
    warnings = []
    warnings.extend(_sharp_corners(solid, limits.min_internal_corner_radius_mm, limits.vertical_tolerance_deg))
    warnings.extend(_thin_walls(solid, limits.min_wall_thickness_mm, limits.vertical_tolerance_deg))
    warnings.extend(_cylindrical_walls(solid, limits.min_wall_thickness_mm))
    warnings.extend(_thread_warnings(spec, _hole_diameters(solid)))
    height = float(solid.bounding_box().max.Z - solid.bounding_box().min.Z)
    allowed = spec.stock_thickness_mm + limits.stock_tolerance_mm
    if height > allowed:
        warnings.append(
            CheckWarning(
                code="cnc.exceeds_stock",
                message=(
                    f"part is {height:.3f} mm tall along Z and the declared stock is "
                    f"{spec.stock_thickness_mm:.3f} mm"
                ),
                detail={"height_mm": _num(height), "stock_thickness_mm": _num(spec.stock_thickness_mm)},
            )
        )
    return tuple(sorted(warnings, key=lambda item: (item.code, item.message)))


def cylinder_radius(face) -> float | None:
    """Radius of a cylindrical face, including a trimmed cylinder.

    ``Face.radius`` is None when OCCT stores the face as a
    ``Geom_RectangularTrimmedSurface``. The basis surface still has the radius.
    """
    direct = getattr(face, "radius", None)
    if isinstance(direct, (int, float)) and not isinstance(direct, bool):
        value = float(direct)
        if math.isfinite(value) and value > 0:
            return value
    try:
        surface = face.geom_adaptor()
    except Exception:
        surface = None
    for _ in range(5):
        if surface is None:
            break
        radius_of = getattr(surface, "Radius", None)
        if callable(radius_of):
            try:
                value = float(radius_of())
            except (TypeError, ValueError):
                value = None
            if value is not None and math.isfinite(value) and value > 0:
                return value
        basis = getattr(surface, "BasisSurface", None)
        if not callable(basis):
            break
        try:
            surface = basis()
        except Exception:
            break
    try:
        from OCP.BRepAdaptor import BRepAdaptor_Surface

        value = float(BRepAdaptor_Surface(face.wrapped).Cylinder().Radius())
    except Exception:
        return None
    if math.isfinite(value) and value > 0:
        return value
    return None


def _feature_limit(absolute: float, over_thickness: float, thickness: float) -> float:
    return max(absolute, thickness * over_thickness)


def _edge_warning(warnings: list, code: str, noun: str, contour, limit: float) -> None:
    if contour.edge_distance_mm + 1e-9 < limit:
        if isinstance(contour, CircleContour):
            where = contour.center
        else:
            where = contour.vertices[0][:2]
        warnings.append(
            CheckWarning(
                code=code,
                message=(
                    f"{noun} at ({where[0]:.2f}, {where[1]:.2f}) is "
                    f"{contour.edge_distance_mm:.3f} mm from the outer edge; "
                    f"minimum is {limit:.3f} mm"
                ),
                detail={
                    "edge_distance_mm": _num(contour.edge_distance_mm),
                    "limit_mm": _num(limit),
                    "at_mm": [where[0], where[1]],
                },
            )
        )


def _slot_warning(warnings: list, contour: PolyContour, limit: float, thickness: float) -> None:
    try:
        width = _cutout_width(contour)
    except Exception as exc:
        warnings.append(_check_failed(exc))
        return
    if width is None or width + 1e-9 >= limit:
        return
    where = contour.vertices[0][:2]
    warnings.append(
        CheckWarning(
            code="plate.slot_width",
            message=(
                f"slot width {width:.3f} mm is below {limit:.3f} mm "
                f"for {thickness:.3f} mm stock"
            ),
            detail={"width_mm": _num(width), "limit_mm": _num(limit), "at_mm": [where[0], where[1]]},
        )
    )


def _sharp_corners(solid, minimum: float, vertical_deg: float) -> list[CheckWarning]:
    cos_limit = math.cos(math.radians(vertical_deg))
    found = []
    try:
        edges = list(solid.edges())
        faces = list(solid.faces())
    except Exception as exc:
        return [_check_failed(exc)]
    for edge in edges:
        try:
            if edge.geom_type != GeomType.LINE or float(edge.length) < _NOISE_MM:
                continue
            if not _edge_is_vertical(edge, cos_limit):
                continue
            try:
                convexity = edge.convexity
            except ValueError:
                continue
            if convexity != Convexity.CONCAVE:
                continue
            found.append(_corner_warning(edge.position_at(0.5), 0.0, minimum))
        except Exception as exc:
            found.append(_check_failed(exc))
    for face in faces:
        try:
            if face.geom_type != GeomType.CYLINDER:
                continue
            radius = cylinder_radius(face)
            if radius is None:
                found.append(
                    _check_failed(
                        RuntimeError("could not read the radius of a cylindrical face")
                    )
                )
                continue
            if radius < _NOISE_MM or _cylinder_span(face, radius) >= _CORNER_SPAN:
                continue
            rotation = face.axis_of_rotation
            if rotation is None or abs(rotation.direction.dot(_Z)) < cos_limit:
                continue
            try:
                convexity = face.convexity
            except ValueError:
                continue
            if convexity != Convexity.CONCAVE:
                continue
            if not _radius_is_small(radius, minimum):
                continue
            found.append(_corner_warning(face.center(), radius, minimum))
        except Exception as exc:
            found.append(_check_failed(exc))
    return found


def _corner_warning(point, radius: float, minimum: float) -> CheckWarning:
    location = _point(point)
    return CheckWarning(
        code="cnc.sharp_internal_corner",
        message=(
            f"internal vertical corner at ({location[0]:.2f}, {location[1]:.2f}, {location[2]:.2f}) mm "
            f"has radius {radius:.3f} mm; minimum is {minimum:.3f} mm"
        ),
        detail={"radius_mm": _num(radius), "limit_mm": _num(minimum), "at_mm": location},
    )


def _radius_is_small(radius: float, minimum: float) -> bool:
    if minimum <= 0:
        return radius <= 1e-6
    return radius + 1e-9 < minimum


def _thin_walls(solid, minimum: float, vertical_deg: float) -> list[CheckWarning]:
    if minimum <= 0:
        return []
    sin_limit = math.sin(math.radians(vertical_deg))
    # Horizontal faces (floors) and vertical faces (walls) are both parallel
    # pairs. Faces in between are the drafted case this phase does not measure.
    try:
        candidates = list(solid.faces())
    except Exception as exc:
        return [_check_failed(exc)]
    faces = []
    for face in candidates:
        try:
            if face.geom_type != GeomType.PLANE or float(face.area) < _NOISE_MM:
                continue
            normal = face.normal_at()
            tilt = abs(normal.dot(_Z))
            if tilt <= sin_limit or tilt >= math.cos(math.radians(vertical_deg)):
                faces.append(face)
        except Exception as exc:
            return [_check_failed(exc)]
    found = []
    for index, left in enumerate(faces):
        try:
            normal_left = left.normal_at()
            for right in faces[index + 1 :]:
                normal_right = right.normal_at()
                if normal_left.dot(normal_right) > -0.999:
                    continue
                distance, on_left, on_right = left.distance_to_with_closest_points(right)
                distance = float(distance)
                if distance <= _CONTACT_MM or distance + 1e-9 >= minimum:
                    continue
                mid = (on_left + on_right) / 2.0
                points_away = (on_left - mid).dot(normal_left) > 0 and (on_right - mid).dot(normal_right) > 0
                if not points_away or not solid.is_inside(mid):
                    continue
                found.append(_wall_warning(distance, mid, minimum))
        except Exception as exc:
            found.append(_check_failed(exc))
    return found


def _cylindrical_walls(solid, minimum: float) -> list[CheckWarning]:
    """Wall between two coaxial cylinders, such as a bored tube."""
    if minimum <= 0:
        return []
    try:
        groups = _cylinder_groups(solid)
    except Exception as exc:
        return [_check_failed(exc)]
    found = []
    for index, left in enumerate(groups):
        for right in groups[index + 1 :]:
            try:
                if not _coaxial(left["axis"], right["axis"]):
                    continue
                distance = abs(left["radius"] - right["radius"])
                if distance <= _CONTACT_MM or distance + 1e-9 >= minimum:
                    continue
                larger = left if left["radius"] >= right["radius"] else right
                mid_radius = (left["radius"] + right["radius"]) / 2.0
                mid = _radial_point(larger["axis"], larger["sample"], mid_radius)
                if mid is None or not solid.is_inside(mid):
                    continue
                found.append(_wall_warning(distance, mid, minimum))
            except Exception as exc:
                found.append(_check_failed(exc))
    return found


def _wall_warning(distance: float, mid, minimum: float) -> CheckWarning:
    at = _point(mid)
    return CheckWarning(
        code="cnc.thin_wall",
        message=(
            f"wall or floor of {distance:.3f} mm at "
            f"({at[0]:.2f}, {at[1]:.2f}, {at[2]:.2f}) mm is below {minimum:.3f} mm"
        ),
        detail={"thickness_mm": _num(distance), "limit_mm": _num(minimum), "at_mm": at},
    )


def _thread_warnings(spec: ProcessSpec, hole_diameters: list[float]) -> list[CheckWarning]:
    remaining = list(hole_diameters)
    found = []
    for thread in spec.threads:
        if thread.kind != "tapped":
            continue
        expected = _tap_drill_mm(thread.thread)
        if expected is None:
            found.append(
                CheckWarning(
                    code="cnc.thread_unchecked",
                    message=(
                        f"tapped thread {thread.thread} is not a metric M callout, "
                        "so it was not matched to a hole"
                    ),
                    detail={"thread": thread.thread},
                )
            )
            continue
        tolerance = max(_TAP_MATCH_MM, 0.05 * expected)
        match = next((index for index, diameter in enumerate(remaining) if abs(diameter - expected) <= tolerance), None)
        if match is None:
            found.append(
                CheckWarning(
                    code="cnc.thread_without_hole",
                    message=(
                        f"tapped thread {thread.thread} expects a {expected:.3f} mm tap-drill hole "
                        f"and no cylindrical hole within {tolerance:.3f} mm was found"
                    ),
                    detail={
                        "thread": thread.thread,
                        "tap_drill_mm": _num(expected),
                        "tolerance_mm": _num(tolerance),
                    },
                )
            )
            continue
        remaining.pop(match)
    return found


def _hole_diameters(solid) -> list[float]:
    diameters = []
    for group in _cylinder_groups(solid):
        if group["concave"] and group["span"] >= _HOLE_SPAN:
            diameters.append(group["radius"] * 2.0)
    return diameters


def _cylinder_groups(solid) -> list[dict]:
    groups = []
    for face in solid.faces():
        if face.geom_type != GeomType.CYLINDER:
            continue
        radius = cylinder_radius(face)
        axis = face.axis_of_rotation
        if radius is None or axis is None:
            continue
        try:
            concave = face.convexity == Convexity.CONCAVE
        except ValueError:
            continue
        span = _cylinder_span(face, radius)
        sample = face.center()
        placed = False
        for group in groups:
            if group["concave"] != concave:
                continue
            if abs(group["radius"] - radius) > 0.02 or not _coaxial(group["axis"], axis):
                continue
            group["span"] += span
            placed = True
            break
        if not placed:
            groups.append(
                {"radius": radius, "axis": axis, "span": span, "concave": concave, "sample": sample}
            )
    return groups


def _tap_drill_mm(callout: str) -> float | None:
    match = _THREAD_RE.match(callout.strip())
    if match is None:
        return None
    major = float(match.group(1))
    if match.group(2):
        pitch = float(match.group(2))
    else:
        pitch = _coarse_pitch(major)
    if pitch is None or pitch <= 0 or pitch >= major:
        return None
    return major - pitch


def _coarse_pitch(major: float) -> float | None:
    for size, pitch in _COARSE_PITCH_MM.items():
        if abs(size - major) < 1e-6:
            return pitch
    return None


def _coaxial(left, right) -> bool:
    left_dir = left.direction.normalized()
    right_dir = right.direction.normalized()
    if abs(abs(left_dir.dot(right_dir)) - 1.0) > 1e-3:
        return False
    return _axis_gap(left, right) <= 0.05


def _axis_gap(left, right) -> float:
    delta = right.position - left.position
    direction = left.direction.normalized()
    cross_x = delta.Y * direction.Z - delta.Z * direction.Y
    cross_y = delta.Z * direction.X - delta.X * direction.Z
    cross_z = delta.X * direction.Y - delta.Y * direction.X
    return math.sqrt(cross_x * cross_x + cross_y * cross_y + cross_z * cross_z)


def _radial_point(axis, sample, radius: float):
    direction = axis.direction.normalized()
    origin = axis.position
    delta = sample - origin
    height = delta.dot(direction)
    radial = delta - direction * height
    if radial.length < 1e-6:
        return None
    return origin + direction * height + radial.normalized() * radius


def _edge_is_vertical(edge, cos_limit: float) -> bool:
    direction = edge.position_at(1) - edge.position_at(0)
    if direction.length < 1e-9:
        return False
    return abs(direction.normalized().dot(_Z)) >= cos_limit


def _cylinder_span(face, radius: float) -> float:
    if radius <= 0:
        return 0.0
    span = 0.0
    for edge in face.edges():
        if edge.geom_type == GeomType.CIRCLE:
            span = max(span, float(edge.length) / radius)
    return span


def _cutout_width(contour: PolyContour) -> float | None:
    """Narrowest gap between non-adjacent edges of a closed cutout.

    A triangle has no such pair, so its width is not measured.
    """
    edges = []
    vertices = contour.vertices
    count = len(vertices)
    if count < 4:
        return None
    for index, (x_coord, y_coord, bulge) in enumerate(vertices):
        nxt = vertices[(index + 1) % count]
        edges.append(((x_coord, y_coord), (nxt[0], nxt[1]), bulge))
    best = None
    for index, edge in enumerate(edges):
        for other in range(index + 1, count):
            if other == index + 1 or (index == 0 and other == count - 1):
                continue
            distance = _profile_distance(edge, edges[other])
            if best is None or distance < best:
                best = distance
    return best


def _profile_distance(left, right) -> float:
    if abs(left[2]) < 1e-9 and abs(right[2]) < 1e-9:
        return _segment_distance(left[0], left[1], right[0], right[1])
    left_points = _sample_profile_edge(left)
    right_points = _sample_profile_edge(right)
    best = None
    for index in range(len(left_points) - 1):
        for other in range(len(right_points) - 1):
            distance = _segment_distance(
                left_points[index],
                left_points[index + 1],
                right_points[other],
                right_points[other + 1],
            )
            if best is None or distance < best:
                best = distance
    return 0.0 if best is None else best


def _sample_profile_edge(edge, steps: int = 12) -> list[tuple[float, float]]:
    start, end, bulge = edge
    if abs(bulge) < 1e-9:
        return [start, end]
    chord_x = end[0] - start[0]
    chord_y = end[1] - start[1]
    chord = math.hypot(chord_x, chord_y)
    if chord < 1e-9:
        return [start, end]
    sweep = 4.0 * math.atan(bulge)
    half = sweep / 2.0
    sine = math.sin(half)
    if abs(sine) < 1e-9:
        return [start, end]
    radius = chord / (2.0 * sine)
    # Center sits to the left of the directed chord for a CCW minor arc.
    left_x = -chord_y / chord
    left_y = chord_x / chord
    offset = radius * math.cos(half)
    center = (start[0] + end[0]) / 2.0 + left_x * offset, (start[1] + end[1]) / 2.0 + left_y * offset
    start_angle = math.atan2(start[1] - center[1], start[0] - center[0])
    points = []
    for step in range(steps + 1):
        angle = start_angle + sweep * step / steps
        points.append((center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle)))
    return points


def _segment_distance(p1, q1, p2, q2) -> float:
    d1 = (q1[0] - p1[0], q1[1] - p1[1])
    d2 = (q2[0] - p2[0], q2[1] - p2[1])
    r_vec = (p1[0] - p2[0], p1[1] - p2[1])
    a_len = d1[0] * d1[0] + d1[1] * d1[1]
    e_len = d2[0] * d2[0] + d2[1] * d2[1]
    f_dot = d2[0] * r_vec[0] + d2[1] * r_vec[1]
    c_dot = d1[0] * r_vec[0] + d1[1] * r_vec[1]
    if a_len <= 1e-18 and e_len <= 1e-18:
        return math.hypot(p1[0] - p2[0], p1[1] - p2[1])
    if a_len <= 1e-18:
        s_param = 0.0
        t_param = _clamp(f_dot / e_len)
    elif e_len <= 1e-18:
        t_param = 0.0
        s_param = _clamp(-c_dot / a_len)
    else:
        b_dot = d1[0] * d2[0] + d1[1] * d2[1]
        denom = a_len * e_len - b_dot * b_dot
        s_param = 0.0 if abs(denom) <= 1e-18 else _clamp((b_dot * f_dot - c_dot * e_len) / denom)
        t_param = (b_dot * s_param + f_dot) / e_len
        if t_param < 0.0:
            t_param = 0.0
            s_param = _clamp(-c_dot / a_len)
        elif t_param > 1.0:
            t_param = 1.0
            s_param = _clamp((b_dot - c_dot) / a_len)
    closest_x = p1[0] + d1[0] * s_param - (p2[0] + d2[0] * t_param)
    closest_y = p1[1] + d1[1] * s_param - (p2[1] + d2[1] * t_param)
    return math.hypot(closest_x, closest_y)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _check_failed(exc: BaseException) -> CheckWarning:
    return CheckWarning(
        code="check.failed",
        message=f"sanity check failed and was skipped: {exc}",
        detail={"error_type": type(exc).__name__},
    )


def _point(point) -> list[float]:
    return [_num(point.X), _num(point.Y), _num(point.Z)]


def _num(value: float) -> float:
    return round(float(value), 4)
