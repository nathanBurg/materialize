"""GLB export, assembly manifests, and publish layout."""

import json
import struct
from pathlib import Path

import pytest

from materialize.assembly import location_matrix
from materialize.cli import main
from materialize.errors import CommandError
from materialize.glb import cad_matrix_to_gltf, write_glb
from materialize.jobs import approve
from materialize.publish import publish
from materialize.slice import slice_job
from materialize.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]
PUBLISH_SHA = "a" * 40


class _Vertex:
    def __init__(self, x, y, z):
        self.X = x
        self.Y = y
        self.Z = z


def _glb_json(path: Path) -> dict:
    data = path.read_bytes()
    assert data[:4] == b"glTF"
    length = struct.unpack_from("<I", data, 12)[0]
    chunk = data[20 : 20 + length].strip()
    return json.loads(chunk)


def test_glb_is_y_up_and_colored(tmp_path):
    # CAD triangle in the XY plane. Y-up glTF drops that Y into -Z.
    path = tmp_path / "tri.glb"
    write_glb(
        path,
        [_Vertex(0, 0, 0), _Vertex(2, 0, 0), _Vertex(0, 3, 0)],
        [(0, 1, 2)],
        "#e08a3c",
        "tri",
    )
    document = _glb_json(path)
    color = document["materials"][0]["pbrMetallicRoughness"]["baseColorFactor"]
    assert color[0] == pytest.approx(0xE0 / 255, abs=1e-6)
    assert color[1] == pytest.approx(0x8A / 255, abs=1e-6)
    assert document["materials"][0]["doubleSided"] is True
    accessor = document["accessors"][0]
    # (0, 3, 0) in CAD becomes (0, 0, -3) in glTF.
    assert min(accessor["min"][2], accessor["max"][2]) == pytest.approx(-3.0, abs=1e-5)
    assert max(accessor["min"][1], accessor["max"][1]) == pytest.approx(0.0, abs=1e-5)
    again = tmp_path / "again.glb"
    write_glb(
        again,
        [_Vertex(0, 0, 0), _Vertex(2, 0, 0), _Vertex(0, 3, 0)],
        [(0, 1, 2)],
        "#e08a3c",
        "tri",
    )
    assert path.read_bytes() == again.read_bytes()


def test_cad_translation_becomes_gltf_y():
    from build123d import Box, Pos

    shape = Pos(0, 0, 10) * Box(1, 1, 1)
    matrix = cad_matrix_to_gltf(location_matrix(shape.location))
    assert matrix[12] == pytest.approx(0.0)
    assert matrix[13] == pytest.approx(10.0)
    assert matrix[14] == pytest.approx(0.0)
    assert matrix[15] == pytest.approx(1.0)


def test_assembly_manifest_places_the_lid(tmp_path):
    module = tmp_path / "pair.py"
    module.write_text(
        "from build123d import Box, Color, Compound, Pos\n"
        "PART_NAME = 'pair'\n"
        "def make_assembly():\n"
        "    base = Box(10, 10, 2)\n"
        "    base.label = 'base'\n"
        "    base.color = Color('#e08a3c')\n"
        "    lid = Pos(0, 0, 10) * Box(8, 8, 2)\n"
        "    lid.label = 'lid'\n"
        "    lid.color = Color('#333333')\n"
        "    return Compound(children=[base, lid], label='pair')\n"
    )
    job = tmp_path / "job"
    assert main(["build", str(module), "--out", str(job)]) == 0
    view = json.loads((job / "view.json").read_text())
    assert view["kind"] == "assembly"
    assert view["name"] == "pair"
    assert [part["id"] for part in view["parts"]] == ["base", "lid"]
    assert view["parts"][0]["color"][0] > view["parts"][1]["color"][0]
    base = view["parts"][0]["transform"]
    lid = view["parts"][1]["transform"]
    assert base[12:15] == pytest.approx([0, 0, 0])
    assert lid[13] == pytest.approx(10.0)
    for part in view["parts"]:
        assert (job / part["mesh"]).read_bytes()[:4] == b"glTF"
        assert (job / part["id"] / "model.step").stat().st_size > 0
        assert (job / part["id"] / "model.stl").stat().st_size > 0


def test_cam3_rig_exports_distinct_parts(tmp_path):
    module = ROOT / "examples" / "cam3_rig" / "assembly.py"
    job = tmp_path / "cam3_rig"
    assert main(["build", str(module), "--out", str(job)]) == 0
    view = json.loads((job / "view.json").read_text())
    names = [part["name"] for part in view["parts"]]
    assert names == ["cam3_mount", "camera_board", "lens", "connector"]
    colors = {tuple(part["color"][:3]) for part in view["parts"]}
    assert len(colors) == 4
    by_id = {part["id"]: part for part in view["parts"]}
    mount_shift = sum(abs(value) for value in by_id["cam3_mount"]["transform"][12:15])
    board_shift = sum(abs(value) for value in by_id["camera_board"]["transform"][12:15])
    assert mount_shift == pytest.approx(0.0, abs=1e-4)
    assert board_shift > 5


def test_publish_part_includes_glb_and_view(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", PUBLISH_SHA)
    job = tmp_path / "stage_clip"
    assert main(["build", str(ROOT / "examples" / "stage_clip" / "part.py"), "--out", str(job)]) == 0
    approve(job, "design")
    repo = _quiet_repo(tmp_path / "repo")
    store = LocalStore(tmp_path / "store")
    result = publish(job, store, repo=repo)
    assert result["part_prefix"] == f"parts/{PUBLISH_SHA}/stage_clip"
    prefix = store.root / "parts" / PUBLISH_SHA / "stage_clip"
    assert (prefix / "model.glb").read_bytes()[:4] == b"glTF"
    view = json.loads((prefix / "view.json").read_text())
    assert view["kind"] == "part"
    assert view["git_sha"] == PUBLISH_SHA
    assert view["parts"][0]["mesh"] == "model.glb"
    meta = json.loads((prefix / "meta.json").read_text())
    assert meta["files"]["model.glb"]["sha256"]
    assert "status" not in meta


def test_publish_assembly_uses_the_versioned_prefix(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", PUBLISH_SHA)
    module = tmp_path / "pair.py"
    module.write_text(
        "from build123d import Box, Color, Compound, Pos\n"
        "PART_NAME = 'pair'\n"
        "def make_assembly():\n"
        "    base = Box(4, 4, 1)\n"
        "    base.label = 'base'\n"
        "    base.color = Color('orange')\n"
        "    lid = Pos(0, 0, 5) * Box(3, 3, 1)\n"
        "    lid.label = 'lid'\n"
        "    lid.color = Color('gray')\n"
        "    return Compound(children=[base, lid], label='pair')\n"
    )
    job = tmp_path / "job"
    assert main(["build", str(module), "--out", str(job)]) == 0
    with pytest.raises(CommandError, match="assemblies cannot be approved"):
        approve(job, "design")
    with pytest.raises(CommandError, match="assemblies cannot be sliced"):
        slice_job(job)
    assert json.loads((job / "job.json").read_text())["status"] == "draft"
    repo = _quiet_repo(tmp_path / "repo")
    store = LocalStore(tmp_path / "store")
    options = {"repo": repo, "plan": Path("a.txt")}
    result = publish(job, store, **options)
    assert result["kind"] == "assembly"
    assert result["prefix"] == f"parts/{PUBLISH_SHA}/pair"
    prefix = store.root / "parts" / PUBLISH_SHA / "pair"
    view = json.loads((prefix / "view.json").read_text())
    assert view["git_sha"] == PUBLISH_SHA
    assert (prefix / "base" / "model.glb").is_file()
    assert (prefix / "lid" / "model.step").is_file()
    meta = json.loads((prefix / "meta.json").read_text())
    assert meta["kind"] == "assembly"
    assert "status" not in meta
    stamped = (prefix / "view.json").stat().st_mtime_ns
    again = publish(job, store, **options)
    assert again["prefix"] == result["prefix"]
    assert (prefix / "view.json").stat().st_mtime_ns == stamped


def _quiet_repo(path: Path) -> Path:
    import os
    import subprocess

    path.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "materialize",
            "GIT_AUTHOR_EMAIL": "materialize@example.com",
            "GIT_COMMITTER_NAME": "materialize",
            "GIT_COMMITTER_EMAIL": "materialize@example.com",
        }
    )
    subprocess.check_call(["git", "init"], cwd=path, env=env)
    (path / "a.txt").write_text("a\n")
    subprocess.check_call(["git", "add", "a.txt"], cwd=path, env=env)
    subprocess.check_call(["git", "commit", "-m", "init"], cwd=path, env=env)
    return path
