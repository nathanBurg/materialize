"""Deterministic GLB meshes in millimeters, Y-up.

build123d solids are Z-up. The viewer is Y-up, which is the glTF convention.
Vertex positions are converted on export. Assembly placements use the same
rotation, so a manifest transform lines up with the mesh it places.
"""

import array
import json
import struct
import sys
from pathlib import Path

# Column-major Rx(-90 degrees): CAD (x, y, z) becomes glTF (x, z, -y).
_TO_GLTF = [
    1.0, 0.0, 0.0, 0.0,
    0.0, 0.0, -1.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
]
# Column-major Rx(+90 degrees), the inverse of _TO_GLTF.
_FROM_GLTF = [
    1.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, -1.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
]

IDENTITY = [
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
]


def matmul(left: list[float], right: list[float]) -> list[float]:
    """Multiply two column-major 4x4 matrices."""
    out = [0.0] * 16
    for col in range(4):
        for row in range(4):
            out[col * 4 + row] = sum(left[k * 4 + row] * right[col * 4 + k] for k in range(4))
    return out


def cad_matrix_to_gltf(matrix: list[float]) -> list[float]:
    """Convert a Z-up column-major matrix into the Y-up glTF frame."""
    converted = matmul(_TO_GLTF, matmul(matrix, _FROM_GLTF))
    return [_snap(value) for value in converted]


def gltf_matrix_to_cad(matrix: list[float]) -> list[float]:
    return matmul(_FROM_GLTF, matmul(matrix, _TO_GLTF))


def parse_color(value) -> tuple[float, float, float, float]:
    """Accept #rrggbb, #rrggbbaa, or a sequence of 3 or 4 floats in 0..1."""
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        if len(text) not in {6, 8}:
            raise ValueError(f"bad color {value}")
        channels = [int(text[index : index + 2], 16) / 255 for index in range(0, len(text), 2)]
        if len(channels) == 3:
            channels.append(1.0)
        return tuple(channels)  # type: ignore[return-value]
    channels = [float(channel) for channel in value]
    if len(channels) == 3:
        channels.append(1.0)
    if len(channels) != 4:
        raise ValueError(f"bad color {value}")
    return tuple(channels)  # type: ignore[return-value]


def write_glb(path: Path, vertices, triangles, color, name: str) -> None:
    """Write one faceted mesh. `color` is RGBA in 0..1. Coordinates stay in millimeters."""
    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for tri in triangles:
        i0, i1, i2 = (int(index) for index in tri)
        p0 = _gltf_point(vertices[i0])
        p1 = _gltf_point(vertices[i1])
        p2 = _gltf_point(vertices[i2])
        normal = _face_normal(p0, p1, p2)
        base = len(indices)
        positions.extend((*p0, *p1, *p2))
        normals.extend((*normal, *normal, *normal))
        indices.extend((base, base + 1, base + 2))
    if not indices:
        raise ValueError(f"{name} has no triangles")
    _write_chunks(Path(path), positions, normals, indices, parse_color(color), name)


def atomic_write(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def dump_json(payload: dict) -> bytes:
    return (json.dumps(payload, indent=2) + "\n").encode()


def _write_chunks(path: Path, positions, normals, indices, color, name: str) -> None:
    pos_bytes = _pack("f", positions)
    nrm_bytes = _pack("f", normals)
    idx_bytes = _pack("I", indices)
    blob = pos_bytes + nrm_bytes + idx_bytes
    normal_offset = len(pos_bytes)
    index_offset = normal_offset + len(nrm_bytes)
    count = len(positions) // 3
    pos_min, pos_max = _bounds(pos_bytes)
    red, green, blue, alpha = color
    document = {
        "asset": {"version": "2.0", "generator": "materialize"},
        "scene": 0,
        "scenes": [{"nodes": [0], "extras": {"units": "millimeter"}}],
        "nodes": [{"mesh": 0, "name": name}],
        "meshes": [
            {
                "name": name,
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "NORMAL": 1},
                        "indices": 2,
                        "material": 0,
                    }
                ],
            }
        ],
        "materials": [
            {
                "name": name,
                "doubleSided": True,
                "pbrMetallicRoughness": {
                    "baseColorFactor": [red, green, blue, alpha],
                    "metallicFactor": 0.04,
                    "roughnessFactor": 0.62,
                },
            }
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": count,
                "type": "VEC3",
                "min": pos_min,
                "max": pos_max,
            },
            {"bufferView": 1, "componentType": 5126, "count": count, "type": "VEC3"},
            {"bufferView": 2, "componentType": 5125, "count": len(indices), "type": "SCALAR"},
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": normal_offset, "byteLength": len(nrm_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": index_offset, "byteLength": len(idx_bytes), "target": 34963},
        ],
        "buffers": [{"byteLength": len(blob)}],
    }
    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((4 - len(json_bytes) % 4) % 4)
    bin_pad = b"\x00" * ((4 - len(blob) % 4) % 4)
    total = 12 + 8 + len(json_bytes) + 8 + len(blob) + len(bin_pad)
    header = struct.pack("<4sII", b"glTF", 2, total)
    json_chunk = struct.pack("<II", len(json_bytes), 0x4E4F534A) + json_bytes
    bin_chunk = struct.pack("<II", len(blob) + len(bin_pad), 0x004E4942) + blob + bin_pad
    atomic_write(path, header + json_chunk + bin_chunk)


def _pack(typecode: str, values) -> bytes:
    buf = array.array(typecode, values)
    if sys.byteorder != "little":
        buf.byteswap()
    return buf.tobytes()


def _bounds(raw: bytes) -> tuple[list[float], list[float]]:
    count = len(raw) // 4
    nums = array.array("f")
    nums.frombytes(raw)
    if sys.byteorder != "little":
        nums.byteswap()
    mins = [float(nums[0]), float(nums[1]), float(nums[2])]
    maxs = [float(nums[0]), float(nums[1]), float(nums[2])]
    for index in range(0, count, 3):
        for axis in range(3):
            value = float(nums[index + axis])
            if value < mins[axis]:
                mins[axis] = value
            if value > maxs[axis]:
                maxs[axis] = value
    return mins, maxs


def _gltf_point(vertex) -> tuple[float, float, float]:
    return (float(vertex.X), float(vertex.Z), -float(vertex.Y))


def _face_normal(p0, p1, p2) -> tuple[float, float, float]:
    ax, ay, az = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
    bx, by, bz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
    nx = ay * bz - az * by
    ny = az * bx - ax * bz
    nz = ax * by - ay * bx
    length = (nx * nx + ny * ny + nz * nz) ** 0.5
    if length < 1e-12:
        return (0.0, 1.0, 0.0)
    return (nx / length, ny / length, nz / length)


def _snap(value: float) -> float:
    value = float(value)
    if abs(value) < 1e-9:
        return 0.0
    return round(value, 8)
