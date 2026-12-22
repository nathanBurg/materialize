"""Heat-set insert bosses.

The boss and the checker share one spec: hole diameter, depth (insert length
plus about 1 mm of melt), a boss at least 1.5 times the insert outside
diameter across, and a center dimple so the insert seats on axis.
"""

from dataclasses import dataclass

from materialize.errors import CommandError


@dataclass(frozen=True)
class InsertSpec:
    thread: str
    od_mm: float
    length_mm: float
    hole_diameter_mm: float
    melt_mm: float = 1.0
    wall_factor: float = 1.5
    dimple_mm: float = 0.6

    def __post_init__(self) -> None:
        for name in ("od_mm", "length_mm", "hole_diameter_mm", "melt_mm", "wall_factor", "dimple_mm"):
            value = float(getattr(self, name))
            if value <= 0:
                raise CommandError(f"{self.thread} {name} must be positive")
            object.__setattr__(self, name, value)
        if self.hole_diameter_mm >= self.od_mm:
            raise CommandError(f"{self.thread} hole must be smaller than the insert outside diameter")
        if self.wall_factor < 1.5:
            raise CommandError(
                f"{self.thread} boss must be at least 1.5 times the insert outside diameter across"
            )
        if self.wall_factor * self.od_mm <= self.hole_diameter_mm:
            raise CommandError(f"{self.thread} boss is smaller than its hole")

    @property
    def depth_mm(self) -> float:
        return self.length_mm + self.melt_mm

    @property
    def boss_diameter_mm(self) -> float:
        # Across the boss, not a radial wall of 1.5 * OD (that made a 19 mm M3).
        return self.wall_factor * self.od_mm

    @property
    def wall_mm(self) -> float:
        return (self.boss_diameter_mm - self.hole_diameter_mm) / 2.0


# Short brass M3. The hole is under the outside diameter so the plastic grips
# the knurl. The boss is 1.5 times that outside diameter across (7.5 mm).
INSERTS = {
    "M3": InsertSpec(thread="M3", od_mm=5.0, length_mm=4.0, hole_diameter_mm=4.0),
}


def heat_set_boss(spec: InsertSpec | str, height: float | None = None):
    """Solid boss with the insert hole and a center dimple. Z is up, base on Z=0."""
    if isinstance(spec, str):
        if spec not in INSERTS:
            raise CommandError(f"unknown insert {spec}")
        spec = INSERTS[spec]
    if not isinstance(spec, InsertSpec):
        raise CommandError("heat_set_boss expects an InsertSpec")
    boss_height = float(height if height is not None else spec.depth_mm + 1.5)
    if boss_height < spec.depth_mm + spec.dimple_mm:
        raise CommandError("boss is shorter than the insert depth and dimple")
    from build123d import Cone, Cylinder, Pos

    boss = Pos(0, 0, boss_height / 2) * Cylinder(spec.boss_diameter_mm / 2, boss_height)
    hole = Pos(0, 0, spec.depth_mm / 2) * Cylinder(spec.hole_diameter_mm / 2, spec.depth_mm)
    dimple = Pos(0, 0, spec.depth_mm + spec.dimple_mm / 2) * Cone(
        bottom_radius=spec.hole_diameter_mm / 4,
        top_radius=0.0,
        height=spec.dimple_mm,
    )
    solid = boss - hole - dimple
    solid.label = f"heat_set_{spec.thread}"
    return solid


def audit_boss(
    solid,
    spec: InsertSpec,
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0),
    axis: tuple[float, float, float] = (0.0, 0.0, 1.0),
) -> list[str]:
    """Sample make_part() against the spec along the declared insertion axis.

    `origin` is where the insert enters. `axis` points into the part. +Z is
    the default the catalog boss is built with. A top-face hole uses (0, 0, -1).
    """
    import math

    ox, oy, oz = (float(origin[0]), float(origin[1]), float(origin[2]))
    ax, ay, az = _unit(axis)
    u, v = _perp((ax, ay, az))
    findings = []
    hole_r = spec.hole_diameter_mm / 2

    def point(along: float, radius: float = 0.0, angle: float = 0.0) -> tuple[float, float, float]:
        c = math.cos(angle)
        s = math.sin(angle)
        return (
            ox + ax * along + (u[0] * c + v[0] * s) * radius,
            oy + ay * along + (u[1] * c + v[1] * s) * radius,
            oz + az * along + (u[2] * c + v[2] * s) * radius,
        )

    mid = spec.length_mm / 2
    if not _void(solid, *point(mid)):
        findings.append(f"{spec.thread} hole is not open at the insert depth")
    if not _ring_is(solid, point, mid, hole_r * 0.75, want_solid=False):
        findings.append(f"{spec.thread} bore is smaller than {spec.hole_diameter_mm:g} mm")
    if not _ring_is(solid, point, mid, hole_r + 0.35, want_solid=True):
        findings.append(f"{spec.thread} bore is larger than {spec.hole_diameter_mm:g} mm")
    if not _ring_is(solid, point, mid, hole_r + spec.wall_mm * 0.55, want_solid=True):
        findings.append(f"{spec.thread} wall is thinner than the spec around the circumference")
    if not _void(solid, *point(spec.depth_mm + spec.dimple_mm * 0.4)):
        findings.append(f"{spec.thread} center dimple is missing")
    if _void(solid, *point(spec.depth_mm + spec.dimple_mm + 0.4)):
        findings.append(f"{spec.thread} hole breaks through the boss")
    return findings


def _unit(axis: tuple[float, float, float]) -> tuple[float, float, float]:
    import math

    ax, ay, az = (float(axis[0]), float(axis[1]), float(axis[2]))
    length = math.sqrt(ax * ax + ay * ay + az * az)
    if length < 1e-9:
        raise CommandError("insert axis has no direction")
    return (ax / length, ay / length, az / length)


def _perp(axis: tuple[float, float, float]) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    import math

    ax, ay, az = axis
    helper = (1.0, 0.0, 0.0) if abs(az) > 0.9 else (0.0, 0.0, 1.0)
    ux = ay * helper[2] - az * helper[1]
    uy = az * helper[0] - ax * helper[2]
    uz = ax * helper[1] - ay * helper[0]
    ul = math.sqrt(ux * ux + uy * uy + uz * uz)
    u = (ux / ul, uy / ul, uz / ul)
    vx = ay * u[2] - az * u[1]
    vy = az * u[0] - ax * u[2]
    vz = ax * u[1] - ay * u[0]
    return u, (vx, vy, vz)


def _ring_is(solid, point, along: float, radius: float, want_solid: bool) -> bool:
    import math

    for index in range(12):
        angle = math.tau * index / 12
        x, y, z = point(along, radius, angle)
        if _solid(solid, x, y, z) != want_solid:
            return False
    return True


def _solid(solid, x: float, y: float, z: float) -> bool:
    return _probe(solid, x, y, z) > 0


def _void(solid, x: float, y: float, z: float) -> bool:
    return not _solid(solid, x, y, z)


def undeclared_cavities(
    solid,
    declared: list[tuple[float, float, float]],
    holes: list | None = None,
) -> list[str]:
    """Cylindrical cavities that match a catalog insert but are not declared.

    A heat-set hole is a blind cavity at the catalog hole diameter and about
    the catalog depth. A hole that goes through the part is a plain hole.
    `HOLES` entries with kind ``hole`` are plain holes too. The axis has to
    pass near an `insert_bosses()` origin or the cavity is undeclared. Plain
    holes of another diameter are ignored.
    """
    from build123d import GeomType

    try:
        faces = list(solid.faces().filter_by(GeomType.CYLINDER))
    except Exception:
        return []
    findings = []
    seen = set()
    for face in faces:
        try:
            radius = float(face.radius)
            axis = face.axis_of_rotation
        except Exception:
            continue
        spec = _insert_for_radius(radius)
        if spec is None or axis is None:
            continue
        limits = _axis_limits(face, axis)
        if limits is None:
            continue
        lo, hi = limits
        span = hi - lo
        if min(abs(span - spec.depth_mm), abs(span - spec.length_mm)) > 1.0:
            continue
        origin = (float(axis.position.X), float(axis.position.Y), float(axis.position.Z))
        direction = _unit(
            (float(axis.direction.X), float(axis.direction.Y), float(axis.direction.Z))
        )
        if _through_cavity(solid, origin, direction, lo, hi):
            continue
        if _declared_plain_hole(origin, direction, radius, holes or []):
            continue
        if _near_declared(origin, direction, declared):
            continue
        key = (spec.thread, round(origin[0], 1), round(origin[1], 1), round(origin[2], 1))
        if key in seen:
            continue
        seen.add(key)
        findings.append(
            f"undeclared {spec.thread} heat-set cavity at ({origin[0]:.2f}, {origin[1]:.2f}, {origin[2]:.2f})"
        )
    return findings


def _insert_for_radius(radius: float) -> InsertSpec | None:
    for spec in INSERTS.values():
        if abs(radius - spec.hole_diameter_mm / 2.0) <= 0.15:
            return spec
    return None


def _axis_limits(face, axis) -> tuple[float, float] | None:
    ox, oy, oz = float(axis.position.X), float(axis.position.Y), float(axis.position.Z)
    dx, dy, dz = _unit(
        (float(axis.direction.X), float(axis.direction.Y), float(axis.direction.Z))
    )
    dots = []
    for vertex in face.vertices():
        point = vertex.center()
        dots.append((float(point.X) - ox) * dx + (float(point.Y) - oy) * dy + (float(point.Z) - oz) * dz)
    if len(dots) < 2:
        return None
    return min(dots), max(dots)


def _unit(direction: tuple[float, float, float]) -> tuple[float, float, float]:
    import math

    length = math.sqrt(sum(component * component for component in direction)) or 1.0
    return tuple(component / length for component in direction)


def _through_cavity(solid, origin, direction, lo: float, hi: float) -> bool:
    """Both ends open onto air. A heat-set cavity has a floor."""

    def point(distance: float) -> tuple[float, float, float]:
        return (
            origin[0] + direction[0] * distance,
            origin[1] + direction[1] * distance,
            origin[2] + direction[2] * distance,
        )

    return _void(solid, *point(lo - 0.35)) and _void(solid, *point(hi + 0.35))


def _declared_plain_hole(origin, direction, radius: float, holes: list) -> bool:
    """A HOLES entry with kind ``hole`` is a plain hole, not a missed insert."""
    import math

    for hole in holes:
        if not isinstance(hole, dict) or str(hole.get("kind") or "").lower() != "hole":
            continue
        try:
            hole_radius = float(hole["radius"])
            hx, hy = float(hole["x"]), float(hole["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(hole_radius - radius) > 0.2:
            continue
        # Vertical holes are declared in XY. Compare the axis to that point.
        dx, dy, dz = direction
        if abs(dz) < 0.5:
            continue
        if math.hypot(origin[0] - hx, origin[1] - hy) <= 1.5:
            return True
    return False


def _near_declared(origin, direction, declared) -> bool:
    import math

    dx, dy, dz = direction
    length = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
    dx, dy, dz = dx / length, dy / length, dz / length
    ox, oy, oz = origin
    for item in declared:
        vx, vy, vz = float(item[0]) - ox, float(item[1]) - oy, float(item[2]) - oz
        along = vx * dx + vy * dy + vz * dz
        rx, ry, rz = vx - along * dx, vy - along * dy, vz - along * dz
        if rx * rx + ry * ry + rz * rz <= 2.25:
            return True
    return False


def _probe(solid, x: float, y: float, z: float) -> float:
    from build123d import Box, Pos

    probe = Pos(x, y, z) * Box(0.3, 0.3, 0.3)
    try:
        hit = solid.intersect(probe)
    except Exception:
        return 0.0
    return _volume(hit)


def _volume(hit) -> float:
    if hit is None:
        return 0.0
    volume = getattr(hit, "volume", None)
    if isinstance(volume, (int, float)):
        return float(volume)
    total = 0.0
    for child in list(hit):
        total += float(getattr(child, "volume", 0.0) or 0.0)
    return total
