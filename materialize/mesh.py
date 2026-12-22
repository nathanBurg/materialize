"""3MF and a flat preview from a tessellated solid."""

import zipfile
from pathlib import Path

from PIL import Image, ImageDraw


def write_3mf(path: Path, vertices, triangles) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    model = _model_xml(vertices, triangles)
    with zipfile.ZipFile(path, "w") as archive:
        _writestr(archive, "[Content_Types].xml", _CONTENT_TYPES)
        _writestr(archive, "_rels/.rels", _RELS)
        _writestr(archive, "3D/3dmodel.model", model)


def write_preview(path: Path, vertices, triangles, size: int = 256) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (size, size), (245, 244, 240))
    if not triangles:
        image.save(path, "PNG")
        return
    xs = [float(v.X) for v in vertices]
    ys = [float(v.Y) for v in vertices]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span = max(max_x - min_x, max_y - min_y, 1e-6)
    pad = 16

    def project(vertex):
        px = pad + (float(vertex.X) - min_x) / span * (size - 2 * pad)
        py = size - pad - (float(vertex.Y) - min_y) / span * (size - 2 * pad)
        return (px, py)

    order = sorted(
        range(len(triangles)),
        key=lambda index: sum(float(vertices[int(i)].Z) for i in triangles[index]) / 3,
    )
    draw = ImageDraw.Draw(image)
    for index in order:
        a, b, c = (int(i) for i in triangles[index])
        color = _shade(vertices[a], vertices[b], vertices[c])
        draw.polygon([project(vertices[a]), project(vertices[b]), project(vertices[c])], fill=color)
    image.save(path, "PNG")


def _writestr(archive: zipfile.ZipFile, name: str, data: str) -> None:
    info = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)


def _shade(a, b, c) -> tuple[int, int, int]:
    ux, uy, uz = float(b.X) - float(a.X), float(b.Y) - float(a.Y), float(b.Z) - float(a.Z)
    vx, vy, vz = float(c.X) - float(a.X), float(c.Y) - float(a.Y), float(c.Z) - float(a.Z)
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    length = max((nx * nx + ny * ny + nz * nz) ** 0.5, 1e-9)
    light = 0.35 + 0.65 * abs(nz / length)
    tone = int(40 + 180 * light)
    return (tone, tone - 8, tone - 16)


def _model_xml(vertices, triangles) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">',
        "  <resources>",
        '    <object id="1" type="model">',
        "      <mesh>",
        "        <vertices>",
    ]
    for vertex in vertices:
        lines.append(
            f'          <vertex x="{float(vertex.X):.5f}" y="{float(vertex.Y):.5f}" z="{float(vertex.Z):.5f}"/>'
        )
    lines.append("        </vertices>")
    lines.append("        <triangles>")
    for tri in triangles:
        v1, v2, v3 = (int(i) for i in tri)
        lines.append(f'          <triangle v1="{v1}" v2="{v2}" v3="{v3}"/>')
    lines.extend(
        [
            "        </triangles>",
            "      </mesh>",
            "    </object>",
            "  </resources>",
            "  <build>",
            '    <item objectid="1"/>',
            "  </build>",
            "</model>",
            "",
        ]
    )
    return "\n".join(lines)


_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
"""

_RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""
