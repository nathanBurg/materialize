"""Print-mesh checks: weld, watertight, overhangs, floating features, ceilings.

Supports-off plates fail when a feature starts above the bed unless it is
self-supporting at 45 degrees or a narrow bridge. An internal ceiling with a
hole fails even when it does not read as a cantilever down to the bed.
"""

import math
from collections import Counter, defaultdict


def as_points(vertices) -> list[tuple[float, float, float]]:
    points = []
    for vertex in vertices:
        if hasattr(vertex, "X"):
            points.append((float(vertex.X), float(vertex.Y), float(vertex.Z)))
        else:
            x, y, z = vertex
            points.append((float(x), float(y), float(z)))
    return points


def weld_mesh(vertices, triangles, tol: float = 1e-4):
    """Merge vertices that land in the same tolerance cell. Geometry is unchanged."""
    points = as_points(vertices)
    scale = 1.0 / tol
    mapping = {}
    welded = []
    remap = []
    for point in points:
        key = (round(point[0] * scale), round(point[1] * scale), round(point[2] * scale))
        index = mapping.get(key)
        if index is None:
            index = len(welded)
            mapping[key] = index
            welded.append(point)
        remap.append(index)
    faces = []
    for tri in triangles:
        a, b, c = (remap[int(i)] for i in tri)
        if len({a, b, c}) < 3:
            continue
        faces.append((a, b, c))
    return welded, faces


def watertight_errors(vertices, triangles) -> list[str]:
    points, faces = _normalized(vertices, triangles)
    if not faces:
        return ["mesh has no triangles"]
    counts: Counter = Counter()
    for a, b, c in faces:
        for edge in ((a, b), (b, c), (c, a)):
            counts[_edge(edge)] += 1
    open_edges = sum(1 for count in counts.values() if count != 2)
    if open_edges:
        return [f"mesh is not watertight: {open_edges} edges are not shared by two triangles"]
    shells = _components(faces)
    if shells != 1:
        return [f"mesh has {shells} shells; a print body must be one shell"]
    if not points:
        return ["mesh has no vertices"]
    return []


def overhang_findings(vertices, triangles, *, bed_z: float = 0.0, bridge_width_mm: float = 5.0) -> list[dict]:
    """Flag unsupported starts, steep overhangs, and internal ceilings with holes."""
    points, faces = weld_mesh(vertices, triangles)
    findings = []
    original_bed = bed_z
    if points:
        lowest = min(point[2] for point in points)
        # A part modeled above the bed is dropped onto it. Its own bottom is
        # not an overhang. A ceiling with a hole still counts against the
        # original bed, because dropping the sheet would hide that hole.
        if lowest > bed_z + 0.3:
            bed_z = lowest
    limit = math.sin(math.radians(45.0))
    downward = []
    for index, (a, b, c) in enumerate(faces):
        normal, area = _normal_area(points[a], points[b], points[c])
        if area <= 0 or normal[2] >= -limit:
            continue
        zs = (points[a][2], points[b][2], points[c][2])
        if min(zs) <= original_bed + 0.3:
            continue
        downward.append(index)
    clusters = _triangle_clusters(faces, downward)
    # Built once: a mesh can have many overhang clusters (recessed text, for example).
    edge_faces = _edge_faces(faces)
    for cluster in clusters:
        area, span_x, span_y, loops = _cluster_stats(points, faces, cluster)
        narrow = min(span_x, span_y)
        long = max(span_x, span_y)
        zs = [points[corner][2] for face in (faces[index] for index in cluster) for corner in face]
        above_original = min(zs) > original_bed + 0.3
        bridged = (
            narrow <= bridge_width_mm
            and long >= narrow * 2
            and narrow > 0
            and _supported_both_ends(points, faces, cluster)
        )
        if loops > 1 and area >= 10.0 and above_original:
            findings.append(
                {
                    "check": "ceiling",
                    "severity": "error",
                    "message": (
                        f"internal ceiling with a hole, {area:.1f} mm^2 over air. "
                        "A lid with holes needs support or a redesign."
                    ),
                }
            )
            continue
        if min(zs) <= bed_z + 0.3:
            continue
        if _supported_around(points, faces, cluster, edge_faces):
            continue
        if bridged:
            continue
        if area < 1.0:
            continue
        findings.append(
            {
                "check": "overhang",
                "severity": "error",
                "message": (
                    f"feature starts above the bed and is not self-supporting at 45 degrees "
                    f"({area:.1f} mm^2, span {span_x:.1f} x {span_y:.1f} mm)"
                ),
            }
        )
    return findings


def prepare_print_mesh(vertices, triangles):
    """Weld, then require one watertight shell before a 3MF is written."""
    from materialize.errors import CommandError

    welded, faces = weld_mesh(vertices, triangles)
    errors = watertight_errors(welded, faces)
    if errors:
        raise CommandError("; ".join(errors))
    return _Vectors(welded), faces


class _Vectors:
    """List of points that also expose .X .Y .Z for the 3MF writer."""

    def __init__(self, points):
        self._points = [type("V", (), {"X": x, "Y": y, "Z": z})() for x, y, z in points]

    def __iter__(self):
        return iter(self._points)

    def __len__(self):
        return len(self._points)

    def __getitem__(self, index):
        return self._points[index]


def _normalized(vertices, triangles):
    if vertices and hasattr(vertices[0], "X"):
        return weld_mesh(vertices, triangles)
    return list(vertices), [tuple(int(i) for i in tri) for tri in triangles]


def _edge(pair) -> tuple[int, int]:
    a, b = pair
    return (a, b) if a < b else (b, a)


def _components(faces) -> int:
    neighbors = defaultdict(set)
    for index, (a, b, c) in enumerate(faces):
        for vertex in (a, b, c):
            neighbors[vertex].add(index)
    seen = set()
    count = 0
    for start in range(len(faces)):
        if start in seen:
            continue
        count += 1
        stack = [start]
        seen.add(start)
        while stack:
            current = stack.pop()
            a, b, c = faces[current]
            for vertex in (a, b, c):
                for other in neighbors[vertex]:
                    if other not in seen:
                        seen.add(other)
                        stack.append(other)
    return count


def _triangle_clusters(faces, selected) -> list[list[int]]:
    chosen = set(selected)
    edge_map = defaultdict(list)
    for index in selected:
        a, b, c = faces[index]
        for edge in (_edge((a, b)), _edge((b, c)), _edge((c, a))):
            edge_map[edge].append(index)
    neighbors = defaultdict(set)
    for group in edge_map.values():
        for left in group:
            for right in group:
                if left != right:
                    neighbors[left].add(right)
    seen = set()
    clusters = []
    for start in selected:
        if start in seen or start not in chosen:
            continue
        stack = [start]
        seen.add(start)
        cluster = []
        while stack:
            current = stack.pop()
            cluster.append(current)
            for other in neighbors[current]:
                if other not in seen:
                    seen.add(other)
                    stack.append(other)
        clusters.append(cluster)
    return clusters


def _cluster_stats(points, faces, cluster):
    area = 0.0
    xs = []
    ys = []
    edges = Counter()
    for index in cluster:
        a, b, c = faces[index]
        pa, pb, pc = points[a], points[b], points[c]
        _normal, tri_area = _normal_area(pa, pb, pc)
        area += tri_area
        xs.extend((pa[0], pb[0], pc[0]))
        ys.extend((pa[1], pb[1], pc[1]))
        for edge in (_edge((a, b)), _edge((b, c)), _edge((c, a))):
            edges[edge] += 1
    boundary = [edge for edge, count in edges.items() if count == 1]
    loops = _loops(boundary)
    span_x = (max(xs) - min(xs)) if xs else 0.0
    span_y = (max(ys) - min(ys)) if ys else 0.0
    return area, span_x, span_y, loops


def _edge_faces(faces) -> dict:
    edge_faces = defaultdict(list)
    for index, (a, b, c) in enumerate(faces):
        for edge in (_edge((a, b)), _edge((b, c)), _edge((c, a))):
            edge_faces[edge].append(index)
    return edge_faces


def _supported_around(points, faces, cluster, edge_faces) -> bool:
    """A pocket roof is held by walls below every boundary edge. A cantilever is not."""
    chosen = set(cluster)
    boundary = []
    for index in cluster:
        a, b, c = faces[index]
        for edge in (_edge((a, b)), _edge((b, c)), _edge((c, a))):
            if sum(1 for owner in edge_faces[edge] if owner in chosen) == 1:
                boundary.append(edge)
    if not boundary:
        return False
    face_z = min(points[vertex][2] for index in cluster for vertex in faces[index])
    for edge in boundary:
        held = False
        for owner in edge_faces[edge]:
            if owner in chosen:
                continue
            a, b, c = faces[owner]
            if min(points[a][2], points[b][2], points[c][2]) < face_z - 0.4:
                held = True
                break
        if not held:
            return False
    return True


def _supported_both_ends(points, faces, cluster) -> bool:
    """A span is a bridge only when something below the face holds both ends."""
    verts = []
    for index in cluster:
        a, b, c = faces[index]
        verts.extend((points[a], points[b], points[c]))
    xs = [point[0] for point in verts]
    ys = [point[1] for point in verts]
    zs = [point[2] for point in verts]
    face_z = min(zs)
    if max(xs) - min(xs) >= max(ys) - min(ys):
        axis = 0
        lo, hi = min(xs), max(xs)
        nlo, nhi = min(ys), max(ys)
    else:
        axis = 1
        lo, hi = min(ys), max(ys)
        nlo, nhi = min(xs), max(xs)

    def supported(end: float) -> bool:
        for point in points:
            along = point[axis]
            across = point[1 - axis]
            if abs(along - end) > 1.0:
                continue
            if across < nlo - 1.0 or across > nhi + 1.0:
                continue
            if point[2] < face_z - 0.4:
                return True
        return False

    return supported(lo) and supported(hi)


def _loops(boundary) -> int:
    if not boundary:
        return 0
    graph = defaultdict(list)
    for a, b in boundary:
        graph[a].append(b)
        graph[b].append(a)
    seen = set()
    loops = 0
    for start in list(graph):
        if start in seen:
            continue
        loops += 1
        stack = [start]
        seen.add(start)
        while stack:
            current = stack.pop()
            for other in graph[current]:
                if other not in seen:
                    seen.add(other)
                    stack.append(other)
    return loops


def _normal_area(a, b, c):
    ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length <= 1e-12:
        return (0.0, 0.0, 0.0), 0.0
    return (nx / length, ny / length, nz / length), 0.5 * length
