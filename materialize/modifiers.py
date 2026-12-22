"""Orca modifier volumes for heat-set insert bosses.

The project 3MF keeps the CAD mesh as a normal part and adds one cylinder
per boss. `Metadata/model_settings.config` marks those cylinders
`modifier_part`. The CAD `model.3mf` is left unchanged. `slice` writes this
project under `slice_out/`.

Orca 2.4.2 keeps the parent process infill (gyroid, tagged Sparse infill)
when a modifier only sets `sparse_infill_density` to 100%. The modifier
therefore also sets `wall_loops` high enough that perimeters consume the
cylinder. Leftover pockets still request 100% rectilinear infill.
"""

import math
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from materialize.print_spec import InsertBoss, solid_cylinder

_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
  <Override PartName="/Metadata/model_settings.config" ContentType="text/xml"/>
</Types>
"""

_RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""
# A 0.4 mm nozzle lays a perimeter about this wide. The loop count is the
# cylinder radius divided by that width, plus a spare loop, so the disk is
# walls rather than the parent sparse infill.
_PERIMETER_MM = 0.32


def modifier_settings(radius: float) -> dict[str, str]:
    loops = max(8, math.ceil(radius / _PERIMETER_MM) + 2)
    return {
        "sparse_infill_density": "100%",
        "sparse_infill_pattern": "rectilinear",
        "wall_loops": str(loops),
    }


def cylinder_mesh(boss: InsertBoss, segments: int = 48) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    region = solid_cylinder(boss)
    axis = region.axis
    helper = (1.0, 0.0, 0.0) if abs(axis[0]) < 0.9 else (0.0, 1.0, 0.0)
    u = _unit(_cross(axis, helper))
    v = _cross(axis, u)
    start = region.start
    end = (
        start[0] + axis[0] * region.length,
        start[1] + axis[1] * region.length,
        start[2] + axis[2] * region.length,
    )
    bottom = []
    top = []
    for index in range(segments):
        angle = 2.0 * math.pi * index / segments
        offset = (
            (u[0] * math.cos(angle) + v[0] * math.sin(angle)) * region.radius,
            (u[1] * math.cos(angle) + v[1] * math.sin(angle)) * region.radius,
            (u[2] * math.cos(angle) + v[2] * math.sin(angle)) * region.radius,
        )
        bottom.append((start[0] + offset[0], start[1] + offset[1], start[2] + offset[2]))
        top.append((end[0] + offset[0], end[1] + offset[1], end[2] + offset[2]))
    vertices = [start, end, *bottom, *top]
    bottom0 = 2
    top0 = 2 + segments
    triangles = []
    for index in range(segments):
        nxt = (index + 1) % segments
        triangles.append((0, bottom0 + nxt, bottom0 + index))
        triangles.append((1, top0 + index, top0 + nxt))
        triangles.append((bottom0 + index, bottom0 + nxt, top0 + nxt))
        triangles.append((bottom0 + index, top0 + nxt, top0 + index))
    return vertices, triangles


def read_mesh(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    path = Path(path)
    with zipfile.ZipFile(path) as archive:
        model = archive.read("3D/3dmodel.model")
    root = ET.fromstring(model)
    vertices = []
    triangles = []
    for node in root.iter(f"{{{_NS}}}vertex"):
        vertices.append((float(node.attrib["x"]), float(node.attrib["y"]), float(node.attrib["z"])))
    for node in root.iter(f"{{{_NS}}}triangle"):
        triangles.append((int(node.attrib["v1"]), int(node.attrib["v2"]), int(node.attrib["v3"])))
    if not triangles:
        raise ValueError(f"{path} has no triangles")
    return vertices, triangles


def write_project_3mf(source: Path, dest: Path, bosses: tuple[InsertBoss, ...] | list[InsertBoss], part_name: str = "part") -> None:
    """Write a Bambu/Orca project 3MF. `source` is the CAD mesh from `build`."""
    part_vertices, part_triangles = read_mesh(source)
    meshes = [(part_name, part_vertices, part_triangles, None)]
    for boss in bosses:
        vertices, triangles = cylinder_mesh(boss)
        meshes.append((f"boss-{boss.name}", vertices, triangles, modifier_settings(solid_cylinder(boss).radius)))
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as archive:
        _writestr(archive, "[Content_Types].xml", _CONTENT_TYPES)
        _writestr(archive, "_rels/.rels", _RELS)
        _writestr(archive, "3D/3dmodel.model", _model_xml(meshes))
        _writestr(archive, "Metadata/model_settings.config", _settings_xml(meshes))


def _model_xml(meshes) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<model unit="millimeter" xml:lang="en-US" xmlns="{_NS}">',
        "  <resources>",
    ]
    # Object 1 is the assembly. Mesh objects start at 2 so part ids match.
    for index, (_name, vertices, triangles, _settings) in enumerate(meshes, start=2):
        lines.append(f'    <object id="{index}" type="model">')
        lines.append("      <mesh>")
        lines.append("        <vertices>")
        for x, y, z in vertices:
            lines.append(f'          <vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>')
        lines.append("        </vertices>")
        lines.append("        <triangles>")
        for v1, v2, v3 in triangles:
            lines.append(f'          <triangle v1="{v1}" v2="{v2}" v3="{v3}"/>')
        lines.append("        </triangles>")
        lines.append("      </mesh>")
        lines.append("    </object>")
    lines.append('    <object id="1" type="model">')
    lines.append("      <components>")
    for index in range(2, 2 + len(meshes)):
        lines.append(f'        <component objectid="{index}"/>')
    lines.append("      </components>")
    lines.append("    </object>")
    lines.extend(
        [
            "  </resources>",
            "  <build>",
            '    <item objectid="1"/>',
            "  </build>",
            "</model>",
            "",
        ]
    )
    return "\n".join(lines)


def _settings_xml(meshes) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<config>",
        '  <object id="1">',
        f'    <metadata key="name" value="{_xml(meshes[0][0])}"/>',
    ]
    for index, (name, _vertices, _triangles, settings) in enumerate(meshes, start=2):
        subtype = "modifier_part" if settings else "normal_part"
        lines.append(f'    <part id="{index}" subtype="{subtype}">')
        lines.append(f'      <metadata key="name" value="{_xml(name)}"/>')
        lines.append('      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>')
        for key, value in (settings or {}).items():
            lines.append(f'      <metadata key="{key}" value="{_xml(value)}"/>')
        lines.append(
            '      <mesh_stat edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>'
        )
        lines.append("    </part>")
    lines.extend(
        [
            "  </object>",
            "  <plate>",
            '    <metadata key="plater_id" value="1"/>',
            '    <metadata key="plater_name" value=""/>',
            '    <metadata key="locked" value="false"/>',
            "    <model_instance>",
            '      <metadata key="object_id" value="1"/>',
            '      <metadata key="instance_id" value="0"/>',
            '      <metadata key="identify_id" value="1"/>',
            "    </model_instance>",
            "  </plate>",
            "</config>",
            "",
        ]
    )
    return "\n".join(lines)


def _xml(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _writestr(archive: zipfile.ZipFile, name: str, data: str) -> None:
    info = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)


def _unit(vector):
    length = math.sqrt(sum(v * v for v in vector))
    return (vector[0] / length, vector[1] / length, vector[2] / length)


def _cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )
