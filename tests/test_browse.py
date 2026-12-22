"""Read-only store browsing and preview routes."""

import io
import json
import os
import struct
import zipfile
from http.client import HTTPConnection
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from materialize.browse import ObjectMissing, StoreBrowser, default_tab
from materialize.errors import CommandError
from materialize.storage import LocalStore, S3Store
from materialize.view import Viewer
from tests.test_view import _moto_server

PART = "parts/abc1234/clip"
SLICE = PART + "/p1s/slices/0123456789ab"
GCODE = b"""; estimated printing time (normal mode) = 1m 2s
; filament used [g] = 1.25
G90
M82
;LAYER_CHANGE
G0 Z0.2
G1 X1 E1 F1200
G92 E0
G1 X2 E1
;LAYER_CHANGE
G0 Z0.4
G91
M83
G1 Y1 E0.5
G1 Y1 E0.5
G1 Y1 E-0.2
G1 Y1
"""
PNG = b"\x89PNG\r\n\x1a\npreview"


def _zip(**files) -> bytes:
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return result.getvalue()


def _mesh_3mf() -> bytes:
    return _zip(**{"3D/3dmodel.model": b"""
        <model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
          <resources><object id="1"><mesh><vertices>
            <vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>
          </vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources>
          <build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 10 20 30"/></build>
        </model>"""})


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path / "store")


def test_local_listing_head_and_cap(store):
    store.put("parts/a/model.glb", b"glTF")
    store.put("parts/a/model.step", b"step-data")
    store.put("parts/b/model.stl", b"solid")
    browser = StoreBrowser(store, max_bytes=4)
    assert [row["name"] for row in browser.list()["dirs"]] == ["blobs", "parts"]
    first = browser.list("parts", limit=1)
    assert [row["name"] for row in first["dirs"]] == ["a"]
    second = browser.list("parts/", limit=1, cursor=first["next_cursor"])
    assert [row["name"] for row in second["dirs"]] == ["b"]
    assert second["next_cursor"] is None
    assert [row["name"] for row in browser.list("parts/a")["files"]] == ["model.glb", "model.step"]
    info = browser.head("parts/a/model.glb")
    assert (info["size"], info["kind"], info["content_type"]) == (4, "glb", "model/gltf-binary")
    assert info["modified"] > 0
    assert browser.get("parts/a/model.glb") == b"glTF"
    with pytest.raises(CommandError, match="4 byte limit"):
        browser.get("parts/a/model.step")


@pytest.mark.parametrize("key", ["", "../secret", "a/../b", "/absolute", "a\\b", "a\0b", "a\nb", "https://a/b", "C:/x"])
def test_rejects_unsafe_keys(store, key):
    browser = StoreBrowser(store)
    for method in (browser.head, browser.get, browser.metadata, browser.mesh, browser.slice):
        with pytest.raises(CommandError, match="invalid object key"):
            method(key)
    if key:
        with pytest.raises(CommandError, match="invalid object key"):
            browser.list(key)


def test_local_symlink_cannot_escape(store, tmp_path):
    store.root.mkdir()
    other = tmp_path / "outside"
    other.write_bytes(b"private")
    (store.root / "link").symlink_to(other)
    browser = StoreBrowser(store)
    assert browser.list()["files"] == []
    with pytest.raises(CommandError, match="escapes local store"):
        browser.get("link")


def test_metadata_traceability_and_redaction(store):
    digest = "ab" * 32
    part = {
        "part": "clip", "git_sha": "abc1234", "dirty": True, "diff_sha256": "cd" * 32,
        "tools": {"build123d": "0.9", "remote": "https://user:secret@host.test/repo"},
        "files": {"model.glb": {"sha256": digest, "bytes": 4}},
        "params": {"https://user:secret@host.test/key": ["https://user:secret@host.test/value"]},
    }
    store.put(PART + "/model.glb", b"glTF")
    store.put(PART + "/meta.json", json.dumps(part).encode())
    store.put(PART + "/view.json", b"bad JSON")
    slice_meta = {
        "part": "clip", "git_sha": "abc1234", "printer": "p1s", "bed_type": "Textured PEI Plate",
        "profile_names": {"machine": "Bambu Lab P1S"},
        "profiles": {"machine": {"name": "Bambu Lab P1S", "sha256": digest}},
        "tools": {"orca": "2.3"}, "estimated_seconds": 62, "estimated_grams": 1.25,
        "files": {"job.gcode.3mf": {"sha256": digest, "bytes": 5}},
    }
    store.put(SLICE + "/job.gcode.3mf", b"slice")
    store.put(SLICE + "/meta.json", json.dumps(slice_meta).encode())
    browser = StoreBrowser(store)
    meta = browser.metadata(PART + "/model.glb")
    assert meta["traceability"]["git_sha"] == part["git_sha"]
    assert meta["traceability"]["diff_sha256"] == part["diff_sha256"]
    assert meta["traceability"]["files"] == part["files"]
    assert meta["sidecars"]["view.json"] == {"error": "invalid JSON"}
    assert "secret" not in json.dumps(meta)
    trace = browser.metadata(SLICE + "/job.gcode.3mf")["traceability"]
    assert trace["gcode_sha256"] == digest
    assert trace["slice_id"] == "0123456789ab"
    for field in ("profiles", "tools", "printer", "bed_type"):
        assert trace[field] == slice_meta[field]


def test_snapshot_and_run_metadata(store):
    store.put("snapshots/abc/model.stl", b"solid")
    store.put("snapshots/abc/manifest.json", b'{"commit":"abc","files":[{"path":"model.stl","size":5,"sha256":"hash"}]}')
    store.put("snapshots/abc/commit_meta.json", b'{"sha":"abc","message":"initial"}')
    store.put("runs/run-1/outcome.json", b'{"run_id":"run-1","status":"done","frames":[]}')
    browser = StoreBrowser(store)
    trace = browser.metadata("snapshots/abc/model.stl")["traceability"]
    assert trace == {"git_sha": "abc", "files": {"model.stl": {"bytes": 5, "sha256": "hash"}}}
    trace = browser.metadata("runs/run-1/outcome.json")["traceability"]
    assert trace["run_id"] == "run-1"
    assert trace["outcome"]["status"] == trace["status"] == "done"


def test_mesh_previews(store):
    store.put(PART + "/model.step", b"step")
    browser = StoreBrowser(store)
    with pytest.raises(ObjectMissing, match="STEP has no preview"):
        browser.mesh(PART + "/model.step")
    store.put(PART + "/model.glb", b"glTF")
    store.put(PART + "/model.stl", b"solid")
    store.put(PART + "/model.3mf", _mesh_3mf())
    assert browser.mesh(PART + "/model.step") == browser.mesh(PART + "/model.glb") == (b"glTF", "model/gltf-binary")
    assert browser.mesh(PART + "/model.stl") == (b"solid", "model/stl")
    result, content_type = browser.mesh(PART + "/model.3mf")
    assert content_type == "model/stl"
    assert len(result) == 134
    assert struct.unpack_from("<I", result, 80) == (1,)
    assert struct.unpack_from("<9f", result, 96) == (10, 20, 30, 11, 20, 30, 10, 21, 30)


def test_slice_layers_and_sampling(store):
    store.put("test.gcode", GCODE)
    browser = StoreBrowser(store)
    result = browser.slice("test.gcode")
    assert result["layer_count"] == 2
    assert result["bbox"] == {"min": [0, 0, .2], "max": [2, 2, .4]}
    assert result["layers"][1]["types"][0]["segments"] == [2, 0, .4, 2, 1, .4, 2, 1, .4, 2, 2, .4]
    assert result["travel_count"] == 4
    assert result["totals"] == {"estimated_seconds": 62, "estimated_grams": 1.25}
    assert not result["truncated"]
    browser.max_segments = 2
    sampled = browser.slice("test.gcode")
    assert sampled["truncated"]
    assert sampled["bbox"] == result["bbox"]
    assert [len(layer["types"][0]["segments"]) for layer in sampled["layers"]] == [6, 6]
    store.put("no-markers.gcode", GCODE.replace(b";LAYER_CHANGE\n", b""))
    assert browser.slice("no-markers.gcode")["layer_count"] == 2


def test_slice_archive_and_plate_preview(store):
    archive = _zip(**{
        "Metadata/plate_1.gcode": b"G0 Z.2\nG1 X1 E1\n",
        "Metadata/plate_1.png": PNG,
        "Metadata/slice_info.config": b'<config><plate><metadata key="prediction" value="98"/></plate></config>',
    })
    key = SLICE + "/job.gcode.3mf"
    store.put(key, archive)
    browser = StoreBrowser(store)
    result = browser.slice(key)
    assert result["layer_count"] == 1
    assert result["totals"] == {"estimated_seconds": 98}
    assert result["preview_key"] is None
    assert result["preview_png"].startswith("iVBOR")
    store.put(SLICE + "/preview.png", PNG)
    result = browser.slice(key)
    assert result["preview_key"] == SLICE + "/preview.png"
    assert "preview_png" not in result
    with pytest.raises(CommandError, match="byte limit"):
        StoreBrowser(store, max_bytes=8).slice(key)


def test_s3_listing_and_get(monkeypatch):
    server, port = _moto_server()
    try:
        for key, value in {
            "MATERIALIZE_STORAGE": "s3", "S3_BUCKET": "browse-test", "S3_REGION": "us-east-1",
            "S3_ACCESS_KEY_ID": "testing", "S3_SECRET_ACCESS_KEY": "testing",
            "S3_ENDPOINT_URL": f"http://127.0.0.1:{port}",
        }.items():
            monkeypatch.setenv(key, value)
        store = S3Store.from_env()
        store.client.create_bucket(Bucket=store.bucket)
        store.put("parts/a/model.glb", b"glTF")
        store.put("parts/b/model.stl", b"solid")
        browser = StoreBrowser(store, max_bytes=4)
        page = browser.list("parts", 1)
        assert page["dirs"][0]["name"] == "a"
        page = browser.list("parts", 1, page["next_cursor"])
        assert page["dirs"][0]["name"] == "b"
        assert page["next_cursor"] is None
        assert browser.list("parts/a")["files"][0]["size"] == 4
        assert browser.head("parts/a/model.glb")["etag"]
        assert browser.get("parts/a/model.glb") == b"glTF"
        with pytest.raises(CommandError, match="4 byte limit"):
            browser.get("parts/b/model.stl")
        with pytest.raises(ObjectMissing):
            browser.head("parts/missing")
    finally:
        server.stop()


def _http(viewer, path, method="GET", **headers):
    connection = HTTPConnection("127.0.0.1", viewer.port, timeout=4)
    try:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def test_http_store_routes_and_guards(store, monkeypatch):
    store.put(PART + "/model.glb", b"glTF")
    store.put(PART + "/model.step", b"step")
    store.put(PART + "/meta.json", b'{"git_sha":"abc1234"}')
    store.put(SLICE + "/plate.gcode", GCODE)
    writes = {}
    for method in ("put", "put_if_absent", "delete", "copy"):
        writes[method] = Mock(side_effect=AssertionError("store write"))
        monkeypatch.setattr(store, method, writes[method], raising=False)
    viewer = Viewer([], store=store, port=0, token="view-secret")
    viewer.start()
    try:
        assert viewer.info()["browse_url"] == viewer.url + "browse"
        headers = {"Authorization": "Bearer view-secret"}
        root = "/api/store/"
        paths = {action: root + action + "?" + urlencode({"key": PART + "/model.glb"})
                 for action in ("head", "meta", "get", "mesh")}
        paths["list"] = root + "list?" + urlencode({"prefix": PART})
        paths["home"] = root + "home"
        paths["assembly"] = root + "assembly?" + urlencode({"prefix": PART.rpartition("/")[0]})
        paths["slices"] = root + "slices?" + urlencode({"key": PART})
        paths["slice"] = root + "slice?" + urlencode({"key": SLICE + "/plate.gcode"})
        for action, path in paths.items():
            assert _http(viewer, path)[0] == 401
            status, response_headers, body = _http(viewer, path, **headers)
            assert status == 200
            if action in {"get", "mesh"}:
                assert response_headers["x-content-type-options"] == "nosniff"
                assert response_headers["content-disposition"] == "inline"
                assert response_headers["content-type"] == "model/gltf-binary"
                assert body == b"glTF"
            else:
                field = {"head": "size", "meta": "traceability", "list": "files", "slice": "layers",
                         "home": "groups", "assembly": "parts", "slices": "found"}[action]
                assert field in json.loads(body)
        assert _http(viewer, paths["get"], "HEAD", **headers)[2] == b""
        assert _http(viewer, "/browse", **headers)[0] == 200
        assert _http(viewer, "/browse.js", **headers)[0] == 200
        assert _http(viewer, "/glb.js", **headers)[0] == 200
        status, redirect, _ = _http(viewer, "/browse?token=view-secret")
        assert status == 303 and redirect["location"] == "/browse"
        assert "materialize_view=" in redirect["set-cookie"]
        assert _http(viewer, paths["list"], Host=f"attacker.test:{viewer.port}", **headers)[0] == 403
        assert _http(viewer, paths["list"], Origin="http://attacker.test", **headers)[0] == 403
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            status, response_headers, _ = _http(viewer, paths["get"], method, **headers)
            assert status == 405
            assert response_headers["allow"] == "GET, HEAD"
        assert _http(viewer, root + "get?key=../hidden", **headers)[0] == 400
        assert _http(viewer, root + "get?key=missing", **headers)[0] == 404

        monkeypatch.setattr(store, "stat", Mock(side_effect=RuntimeError("unredacted-secret")))
        status, _, body = _http(viewer, paths["get"], **headers)
        assert status == 500
        assert json.loads(body) == {"ok": False, "error": "internal error"}
        for mock in writes.values():
            mock.assert_not_called()
    finally:
        viewer.stop()


def test_http_without_store():
    viewer = Viewer([], port=0)
    viewer.start()
    try:
        status, _, body = _http(viewer, "/api/store/list")
        assert status == 400
        assert "no store configured" in json.loads(body)["error"]
    finally:
        viewer.stop()


CAD = "cad/v0/phase1/e2ad0d0"


def test_home_groups_and_cache(store):
    keys = [
        "cad/v0/phase1/1111111/base/model.stl",
        CAD + "/carriage/model.stl",
        CAD + "/slide/model.3mf",
        CAD + "/manifest.json",
        "parts/1234567/scope/carriage/model.glb",
        "parts/1234567/scope/view.json",
    ]
    for i, key in enumerate(keys):
        store.put(key, str(i).encode())
        os.utime(store.root / key, (100 + i, 100 + i))
    store.put("cad/history/index.json", json.dumps({"commits": {
        "e2ad0d0" + "a" * 33: {"subject": "Fit the carriage", "branch": "phase1"},
        "9999999": {"subject": "Unrelated"},
    }}).encode())
    browser = StoreBrowser(store)
    result = browser.home()
    groups = {row["label"]: row["entries"] for row in result["groups"]}
    assert [row["commit"] for row in groups["cad/v0/phase1"]] == ["e2ad0d0", "1111111"]
    assert [row["part_count"] for row in groups["cad/v0/phase1"]] == [2, 1]
    assert groups["cad/v0/phase1"][0]["has_manifest"]
    assert groups["cad/v0/phase1"][0]["subject"] == "Fit the carriage"
    assert groups["cad/v0/phase1"][0]["branch"] == "phase1"
    assert "subject" not in groups["cad/v0/phase1"][1]
    assert groups["parts/1234567"][0]["kind"] == "assembly"
    assert groups["parts/1234567"][0]["has_assembly_view"]
    store.put("cad/v0/phase1/2222222/stand/model.glb", b"new")
    assert browser.home() == result


def test_assembly_plan_instances_and_mesh_preference(store, tmp_path):
    for key in ("carriage/model.glb", "carriage/model.stl", "carriage/model.3mf", "base/model.stl",
                "slide/model.3mf", "step/model.step"):
        store.put(CAD + "/" + key, b"model")
    result = StoreBrowser(store).assembly(CAD)
    assert result["placement"]["mode"] == "none"
    assert result["placement"]["banner"].startswith("Placement is not recorded for this commit.")
    assert all(part["placement"]["matrix"] is None for part in result["parts"])
    assert {part["id"]: part["mesh_kind"] for part in result["parts"]} == {
        "base": "stl", "carriage": "glb", "slide": "3mf", "step": None,
    }
    plan = {"parts": [
        {"id": "carriage", "placement": [
            {"instance": instance, "translation": [i, 20, 30], "rotation_deg": [0, 0, 120]}
            for i, instance in enumerate("abc")
        ]},
        {"id": "base", "placement": "above the floor"},
        {"id": "slide", "placement": {"translation": ["0", 0, 0]}},
    ]}
    plan_key = "plans/v0_assembly/microscope_v0.expanded.json"
    store.put(plan_key, json.dumps(plan).encode())
    result = StoreBrowser(store).assembly(CAD)
    assert result["placement"]["mode"] == "partial"
    assert result["placement"]["source_key"] == plan_key
    parts = {part["id"]: part for part in result["parts"]}
    assert {parts[f"carriage:{instance}"]["mesh_key"] for instance in "abc"} == {CAD + "/carriage/model.glb"}
    matrix = parts["carriage:b"]["placement"]["matrix"]
    assert matrix[:4] == pytest.approx([-.5, .8660254, 0, 0])
    assert matrix[12:] == [1, 20, 30, 1]
    assert parts["base"]["placement"]["matrix"] is None
    assert parts["slide"]["placement"]["matrix"] is None
    local = tmp_path / "placement.json"
    local.write_text(json.dumps({"parts": [{"id": "base", "placement": {"translation": [7, 8, 9]}}]}))
    result = StoreBrowser(store, placement_file=local).assembly(CAD)
    assert result["placement"]["source_key"] == local.name
    assert result["parts"][0]["placement"]["matrix"][12:] == [7, 8, 9, 1]


def test_published_assembly_converts_gltf_frame(store):
    prefix = "parts/abcdef0/scope"
    store.put(prefix + "/clip/model.glb", b"glTF")
    transform = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10, 30, -20, 1]
    store.put(prefix + "/view.json", json.dumps({"parts": [
        {"id": "clip", "name": "Clip", "mesh": "clip/model.glb", "transform": transform},
    ]}).encode())
    result = StoreBrowser(store).assembly(prefix)
    assert result["placement"]["mode"] == "recorded"
    assert result["placement"]["source_key"] == prefix + "/view.json"
    assert result["parts"][0]["placement"]["matrix"][12:] == [10, 20, 30, 1]


def test_slice_lookup_matches_revisions_assembly_prints_and_plates(store):
    part = CAD + "/carriage"
    model = part + "/model.stl"
    store.put(model, b"solid")
    store.put(part + "/job.json", b'{"slice":null}')
    empty = StoreBrowser(store).slices_for(model)
    assert empty["found"] == []
    assert part + "/" in empty["searched"]
    assert "No slice found." in empty["note"]
    assert "job.json says this part has not been sliced" in empty["note"]
    matching = "e2ad0d0" + "a" * 33
    other = "1c85711" + "b" * 33
    published = f"parts/{matching}/carriage/p1s/slices/s1/job.gcode.3mf"
    same = f"cad/v0/assembly/{matching}/prints/p1s/carriage/job.gcode.3mf"
    different = f"cad/v0/assembly/{other}/prints/p1s/carriage/job.gcode.3mf"
    plate = f"cad/v0/assembly/{matching}/prints/plates/01/plate.gcode.3mf"
    same_folder = part + "/direct.gcode"
    for i, key in enumerate((published, same, same_folder, plate, different)):
        store.put(key, str(i).encode())
        os.utime(store.root / key, (100 + i, 100 + i))
    browser = StoreBrowser(store)
    result = browser.slices_for(model)
    assert {row["key"] for row in result["found"]} == {published, same, different, same_folder}
    assert result["found"][0]["key"] == same
    assert result["found"][-1]["key"] == different
    assert not result["found"][-1]["same_commit"]
    assert result["found"][-1]["commit"] == other
    assert result["found"][-1]["source"] == "assembly"
    commit = browser.slices_for(CAD)
    plates = [row for row in commit["found"] if row["kind"] == "plate"]
    assert [row["key"] for row in plates] == [plate]
    assert plates[0]["plate"] == "01"
    assembly = f"parts/{matching}/microscope"
    store.put(assembly + "/view.json", b'{"parts":[]}')
    store.put(assembly + "/carriage/model.glb", b"glTF")
    assert browser.slices_for(assembly)["part"] is None
    assert any(row["key"] == plate for row in browser.slices_for(assembly)["found"])
    assert browser.slices_for(plate)["found"][0]["key"] == plate
    assert default_tab(plate) == default_tab(same_folder) == "slice"
    assert browser.head(plate)["default_tab"] == "slice"
    assert browser.slices_for(plate.rpartition("/")[0] + "/")["found"][0]["kind"] == "plate"


def test_slice_lookup_generalizes_print_tree_without_assembly_prefix(store):
    key = "cad/v0/phase2/abcdef0/prints/mk4/carriage/job.gcode.3mf"
    store.put(key, b"slice")
    result = StoreBrowser(store).slices_for(CAD + "/carriage/model.glb")
    assert result["found"][0]["key"] == key
    assert result["found"][0]["printer"] == "mk4"
    assert "cad/v0/phase2/abcdef0/prints/mk4/" in result["searched"]


def test_slice_parser_feature_types(store):
    data = GCODE.replace(b"G1 X1", b";TYPE:Outer wall\nG1 X1").replace(
        b"G1 X2", b"; FEATURE: Inner wall\nG1 X2")
    store.put("features.gcode", data)
    result = StoreBrowser(store).slice("features.gcode")
    assert result["types"] == [{"type": "Outer wall", "count": 1}, {"type": "Inner wall", "count": 3}]
    assert [entry["type"] for entry in result["layers"][0]["types"]] == ["Outer wall", "Inner wall"]
    assert result["layers"][1]["height"] == .2
    store.put("neutral.gcode", GCODE)
    assert StoreBrowser(store).slice("neutral.gcode")["types"] == [{"type": "Other", "count": 4}]



def test_slice_bed_from_archive_settings(store):
    key = "plate.gcode.3mf"
    archive = _zip(**{
        "Metadata/plate_1.gcode": GCODE,
        "Metadata/project_settings.config": b'{"printable_area":["0x0","256x0","256x256","0x256"]}',
    })
    store.put(key, archive)
    assert StoreBrowser(store).slice(key)["bed"] == {"min": [0, 0], "max": [256, 256]}


def test_part_index_merges_store_layouts_and_resolves_slices(store, monkeypatch):
    sha = "e2ad0d0" + "a" * 33
    repo = f"cad/v0/assembly/{sha}"
    project = repo + "/projects/demo_project/carriage"
    flat = f"cad/v0/phase1/{sha}/carriage"
    published = f"parts/{sha}/carriage"
    same_slice = repo + "/prints/p1s/carriage/job.gcode.3mf"
    published_slice = published + "/mk4/slices/123456789abc/job.gcode.3mf"
    older_sha = "abcdef0"
    older_slice = f"cad/v0/assembly/{older_sha}/prints/p1s/carriage/job.gcode"
    plate = repo + "/prints/plates/carriage-and-base"
    keys = {
        flat + "/model.stl": b"stl",
        flat + "/job.json": b'{"slice":null}',
        project + "/model.3mf": b"3mf",
        project + "/part.py": b"source",
        project + "/provenance.json": b'{"git_sha":"e2ad0d0"}',
        published + "/model.glb": b"glb",
        published + "/meta.json": b'{"printer":"p1s"}',
        same_slice: b"gcode archive",
        published_slice: b"gcode archive",
        older_slice: GCODE,
        plate + "/plate.gcode.3mf": b"gcode archive",
        plate + "/meta.json": b'{"parts":["carriage"]}',
        repo + "/prints/plates/01/plate.gcode.3mf": b"gcode archive",
        "blobs/cad/v0/phase1/1111111/copy/model.stl": b"copy",
    }
    for i, (key, data) in enumerate(keys.items()):
        store.put(key, data)
        modified = 100 if key == older_slice else 101 + i
        os.utime(store.root / key, (modified, modified))
    scan = Mock(wraps=store.iter_objects)
    monkeypatch.setattr(store, "iter_objects", scan)
    browser = StoreBrowser(store)
    browser.home()
    index = browser.part_index()
    assert set(index) == {"carriage"}
    current, older = index["carriage"]
    assert current["normalized_commit"] == sha[:7]
    assert older["normalized_commit"] == older_sha
    assert {row["layout"] for row in current["locations"]} == {"L1", "L2", "L3"}
    assert current["models"] == {
        "stl": flat + "/model.stl", "3mf": project + "/model.3mf", "glb": published + "/model.glb",
    }
    assert {row["key"] for row in current["slices"]} == {same_slice, published_slice, plate + "/plate.gcode.3mf"}
    for key, layout in ((flat + "/model.stl", "L1"), (same_slice, "L2"), (published + "/meta.json", "L3"),
                        (project + "/", "L2"), (project + "/part.py", "L2"), (published_slice, "L3")):
        result = browser.resolve(key)
        assert (result["part"], result["layout"], result["revision"]) == ("carriage", layout, current)
    assert browser.resolve(project + "/missing") is None
    assert browser.resolve(same_slice)["default_tab"] == "slice"
    assert browser.resolve(older_slice)["default_tab"] == "slice"
    plate_result = browser.resolve(plate + "/plate.gcode.3mf")
    assert plate_result["part"] is None
    assert plate_result["revision"]["slices"][0]["parts"] == ["carriage"]
    assert browser.resolve(repo + "/prints/plates/01/plate.gcode.3mf")["revision"]["slices"][0]["parts"] == []
    for commit in (sha, sha[:7], ""):
        part = browser.part("carriage", commit)
        assert part["revision"] == current
        assert part["model_note"] == ""
        assert part["preview_models"]["glb"] == published + "/model.glb"
        assert part["disagreements"] == ["job.json says not sliced but a slice exists"]
        assert part["metadata"]["traceability"]["printer"] == "p1s"
    fallback = browser.part("carriage", older_sha)
    assert fallback["revision"] == older
    assert fallback["preview_models"]["glb"] == published + "/model.glb"
    assert fallback["model_note"] == "Model from commit " + sha
    roots = [call.args[0] for call in scan.call_args_list]
    assert len(roots) == len(set(roots)) and "parts/" in roots  # one walk per prefix, cached


def test_repo_files_collapse_and_remain_browsable(store):
    repo = "cad/v0/assembly/1234567"
    hidden = {"docs/manual.md", "tests/test_part.py", "tools/build.py", "config/defaults.toml", ".gitignore",
              "pyproject.toml", "README.rst", "LICENSE.txt", "notes.md", "manifest.sha256", "files.json"}
    cad = {"projects/demo_project/subdir/clip/model.stl", "prints/p1s/clip/job.gcode.3mf",
           "plan/v0_assembly/scope.expanded.json", "manifest.json", "commit_meta.json"}
    for name in hidden | cad:
        store.put(repo + "/" + name, b"{}")
    browser = StoreBrowser(store)
    result = browser.list(repo)
    assert result["repo_file_count"] == len(hidden)
    assert {row["name"] for row in result["dirs"] + result["files"]} == {
        "projects", "prints", "plan", "manifest.json", "commit_meta.json",
    }
    assert {row["name"] for row in browser.list(repo, show_repo=True)["dirs"]} >= {"docs", "tests"}
    assert browser.list(repo + "/docs")["files"][0]["name"] == "manual.md"
    row = browser.home()["groups"][0]["entries"][0]
    assert row["kind"] == "repo snapshot"
    assert row["part_keys"] == {"clip": repo + "/projects/demo_project/subdir/clip"}
    assert row["part_count"] == 1
    assert row["repo_file_count"] == len(hidden)
    assert row["repo_files"] == []
    expanded = browser.home(show_repo=True)["groups"][0]["entries"][0]
    assert {file["key"][len(repo) + 1:] for file in expanded["repo_files"]} == hidden
    assert browser.list(show_repo=False)["blobs_hidden"]
    assert not browser.list(show_repo=True)["blobs_hidden"]
    assert "blobs" not in {row["name"] for row in browser.list(show_repo=False)["dirs"]}


def test_assembly_repo_plan_and_fallback_order(store, tmp_path):
    sha = "e2ad0d0" + "a" * 33
    repo = f"cad/v0/assembly/{sha}"
    newest = "cad/v0/assembly/abcdef0"
    different = "cad/v0/phase2/1111111"
    path = "/plan/v0_assembly/microscope_v0.expanded.json"
    bucket_plan = "plans/v0_assembly/microscope_v0.expanded.json"
    plan = {"parts": [
        {"id": "base", "placement": {"translation": [1, 2, 3]}},
        {"id": "clip", "placement": [
            {"instance": letter, "translation": [i, 2, 3], "rotation_deg": [0, 0, 120]}
            for i, letter in enumerate("abc")
        ]},
        {"id": "slide", "placement": "over the base"},
        {"id": "stand"},
    ]}
    for part in ("base", "clip", "slide", "stand"):
        for root in (repo + "/projects/demo_project", CAD, different):
            store.put(root + "/" + part + "/model.stl", b"stl")
    for i, key in enumerate((repo + path, newest + path, bucket_plan)):
        store.put(key, json.dumps(plan).encode())
        os.utime(store.root / key, (100 + i, 100 + i))
    # Commit recency is measured from all objects in the snapshot.
    store.put(newest + "/commit_meta.json", b"{}")
    os.utime(store.root / (newest + "/commit_meta.json"), (2_000_000_000, 2_000_000_000))
    browser = StoreBrowser(store)
    for root in (repo, CAD):
        result = browser.assembly(root)
        assert result["placement"]["source_key"] == repo + path
        assert result["placement"]["fallback_commit"] is None
        assert result["placement"]["unplaced"] == ["slide", "stand"]
        assert "2 are in the staging row" in result["placement"]["banner"]
        parts = {part["id"]: part for part in result["parts"]}
        assert parts["base"]["placement"]["matrix"][12:] == [1, 2, 3, 1]
        assert parts["clip:b"]["placement"]["matrix"][:4] == pytest.approx([-.5, .8660254, 0, 0])
        assert parts["clip:c"]["placement"]["matrix"][12:] == [2, 2, 3, 1]
        assert parts["base"]["mesh_key"].startswith(root + "/")
    fallback = browser.assembly(different)["placement"]
    assert fallback["source_key"] == newest + path
    assert fallback["fallback_commit"] == "abcdef0"
    assert "commit abcdef0 may differ" in fallback["banner"]
    local = tmp_path / "placement.json"
    local.write_text(json.dumps(plan))
    assert StoreBrowser(store, placement_file=local).assembly(repo)["placement"]["source_key"] == local.name
    for root in (repo, newest):
        (store.root / (root + path)).unlink()
    assert StoreBrowser(store).assembly(repo)["placement"]["source_key"] == bucket_plan


def test_part_routes_and_camera_asset_without_socket(store):
    from pathlib import Path
    from types import SimpleNamespace
    import tomllib

    from materialize.view import _Handler

    store.put(PART + "/model.glb", b"glb")
    viewer = Viewer([], store=store, port=0)
    handler = SimpleNamespace(server=SimpleNamespace(viewer=viewer), _json=Mock())
    _Handler._store(handler, "part", {"name": ["clip"], "commit": ["abc1234"]})
    status, payload = handler._json.call_args.args
    assert status == 200 and payload["revision"]["models"]["glb"] == PART + "/model.glb"
    _Handler._store(handler, "part", {"name": ["clip"], "commit": ["abc1234"], "root": [PART.rpartition("/")[0]]})
    assert handler._json.call_args.args[0] == 200
    _Handler._store(handler, "resolve", {"key": [PART + "/model.glb"]})
    status, payload = handler._json.call_args.args
    assert status == 200 and payload["default_tab"] == "cad"
    _Handler._store(handler, "resolve", {"key": ["missing"]})
    handler._json.assert_called_with(200, None)
    assert b'href="/camera.js"' in viewer.static_bytes("/browse")[0]
    source, mime = viewer.static_bytes("/camera.js")
    assert b"OrbitControls" in source and mime.startswith("text/javascript")
    config = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert "viewer/camera.js" in config["tool"]["setuptools"]["package-data"]["materialize"]


def test_part_index_keeps_full_commits_with_a_shared_prefix_distinct(store):
    prefix = "abcdef0"
    first = prefix + "1" * 33
    second = prefix + "2" * 33
    for sha in (prefix, first, second):
        store.put(f"parts/{sha}/clip/model.glb", b"glb")
    browser = StoreBrowser(store)
    assert {row["commit"] for row in browser.part_index()["clip"]} == {prefix, first, second}
    for sha in (first, second):
        assert browser.part("clip", sha)["revision"]["models"]["glb"] == f"parts/{sha}/clip/model.glb"
    with pytest.raises(ObjectMissing, match="ambiguous"):
        browser.part("clip", prefix)


def test_assembly_bundle_overlay_places_every_part_for_its_commit(store, tmp_path):
    from materialize.storage import OverlayStore

    commit = "da75552f28d469765f07c62566b8bf553e678235"
    prefix = "cad/v0/assembly/" + commit
    store.put(prefix + "/projects/scope/clip/model.glb", b"glTF")
    store.put(prefix + "/commit_meta.json", b"{}")
    bundle = tmp_path / "bundle"
    (bundle / "clip_A").mkdir(parents=True)
    (bundle / "motor").mkdir()
    (bundle / "clip_A/model.glb").write_bytes(b"glTF")
    (bundle / "motor/model.glb").write_bytes(b"glTF")
    moved = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10, 30, -20, 1]
    (bundle / "view.json").write_text(json.dumps({"git_sha": commit, "parts": [
        {"id": "motor", "mesh": "motor/model.glb", "transform": moved, "kind": "placeholder", "color": [.6, .6, .6, 1]},
        {"id": "clip_A", "mesh": "clip_A/model.glb", "transform": moved, "kind": "printed", "part": "clip"},
    ]}))
    overlay = OverlayStore(store, {"local-bundles/b": bundle})
    browser = StoreBrowser(overlay)
    result = browser.assembly(prefix)
    assert [(part["id"], part["kind"]) for part in result["parts"]] == [("clip_A", "printed"), ("motor", "placeholder")]
    assert result["placement"]["unplaced"] == []
    assert result["parts"][0]["part_key"] == prefix + "/projects/scope/clip"
    assert result["parts"][1]["part_key"] is None and result["parts"][1]["color"] == [.6, .6, .6, 1]
    assert result["parts"][0]["placement"]["matrix"][12:] == [10, 20, 30, 1]
    assert browser.mesh(result["parts"][1]["mesh_key"])
    other = "cad/v0/assembly/1c85711edd97d0d976503e7f145c6ff418868bc5"
    assert browser.assembly(other)["placement"]["source"] != "assembly bundle"


def test_overlay_store_lists_mounts_and_leaves_writes_to_the_base(store, tmp_path):
    from materialize.storage import OverlayStore

    (tmp_path / "a").mkdir()
    (tmp_path / "a/view.json").write_text("{}")
    store.put("keep.txt", b"x")
    overlay = OverlayStore(store, {"local-bundles/a": tmp_path / "a"})
    assert "local-bundles/" in overlay.list_folder("", 10, "")[1]
    assert overlay.list_folder("local-bundles/", 10, "")[1] == ["local-bundles/a/"]
    files, _, _ = overlay.list_folder("local-bundles/a/", 10, "")
    assert [item.key for item in files] == ["local-bundles/a/view.json"]
    assert overlay.stat("local-bundles/a/view.json").size == 2
    assert overlay.read("keep.txt") == b"x"
    assert "keep.txt" in [item.key for item in overlay.list_objects("")]
    assert not any(item.key.startswith("local-bundles/") for item in overlay.list_objects(""))
    assert not (tmp_path / "a/keep.txt").exists()


def test_full_sha_never_merges_with_a_short_legacy_folder(store):
    sha, short = "a" * 40, "a" * 7
    store.put(f"parts/{sha}/carriage/model.glb", b"glTF-part")
    store.put(f"parts/{short}/carriage/model.glb", b"LEGACY-GLB")
    browser = StoreBrowser(store)
    assert {row["commit"] for row in browser.part_index()["carriage"]} == {sha, short}
    chosen = browser.part("carriage", sha)["revision"]
    assert chosen["commit"] == sha and chosen["models"]["glb"] == f"parts/{sha}/carriage/model.glb"
    with pytest.raises(ObjectMissing, match="ambiguous"):
        browser.part("carriage", short)
    with pytest.raises(ObjectMissing):
        browser.part("carriage", "c" * 40)
    with pytest.raises(ObjectMissing):
        browser.part("carriage", "c" * 7)


def test_short_ref_selects_a_unique_full_sha(store):
    sha = "b" * 40
    store.put(f"parts/{sha}/carriage/model.glb", b"glTF")
    assert StoreBrowser(store).part("carriage", sha[:7])["revision"]["commit"] == sha


def test_home_lists_history_snapshots_and_reads_the_per_repo_index(store):
    sha = "d" * 40
    snap = f"history/example-bucket/snapshots/{sha}"
    store.put(snap + "/projects/scope/clip/model.stl", b"stl")
    store.put(snap + "/manifest.json", json.dumps({"files": [
        {"path": "README.md", "sha256": "0" * 64, "size": 3, "uploaded": False}]}).encode())
    store.put("cad/history/example-bucket/index.json", json.dumps({"repo": "example-bucket", "snapshots": [
        {"sha": sha, "prefix": snap, "track": "assembly", "subject": "Add clip", "parents": []}]}).encode())
    browser = StoreBrowser(store)
    group = next(row for row in browser.home()["groups"] if row["label"] == "history/example-bucket/snapshots")
    entry = group["entries"][0]
    assert entry["prefix"] == snap and entry["kind"] == "repo snapshot" and entry["subject"] == "Add clip"
    assert browser.part_index()["clip"][0]["commit"] == sha
    trace = browser.metadata(snap + "/manifest.json")["traceability"]
    assert trace["files"]["README.md"]["uploaded"] is False


def test_prefixes_are_configurable_and_other_cad_namespaces_resolve(store):
    sha = "e" * 40
    store.put(f"artifacts/{sha}/carriage/model.glb", b"glTF")
    store.put("cad/v1/phase1/" + sha[:7] + "/clip/model.stl", b"stl")
    browser = StoreBrowser(store, prefixes={"parts": "artifacts"})
    assert browser._locate(f"artifacts/{sha}/carriage")[:2] == ("L3", sha)
    assert browser._locate("cad/v1/phase1/" + sha[:7] + "/clip")[0] == "L1"
    assert browser._locate(f"parts/{sha}/carriage") is None
    assert set(browser.part_index()) == {"carriage", "clip"}


def test_published_assembly_reads_placement_json_and_keeps_shared_mesh_members(store):
    sha = "f" * 40
    root = f"parts/{sha}/scope"
    store.put(root + "/clip/model.glb", b"glTF")
    move = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10, 30, -20, 1]
    other = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 1, 2, 3, 1]
    store.put(root + "/view.json", json.dumps({"parts": [
        {"id": "clip", "mesh": "clip/model.glb", "transform": move},
        {"id": "clip2", "mesh": "clip/model.glb"},
    ]}).encode())
    store.put(root + "/placement.json", json.dumps({
        "schema": 1, "assembly": "scope", "commit": sha,
        "plan": {"path": "plan/scope.json", "sha256": "1" * 64},
        "placements": [{"id": "clip2", "transform": other}],
    }).encode())
    browser = StoreBrowser(store)
    for prefix in (root, f"parts/{sha}"):
        result = browser.assembly(prefix)
        parts = {part["id"]: part for part in result["parts"]}
        assert set(parts) == {"clip", "clip2"}
        assert parts["clip"]["placement"]["source"] == "view.json"
        assert parts["clip2"]["placement"]["source"] == "placement.json"
        assert parts["clip2"]["placement"]["matrix"][12:] == [1, -3, 2, 1]
        assert result["placement"]["plan"] == {"path": "plan/scope.json", "sha256": "1" * 64}
        assert result["placement"]["unplaced"] == [] and result["prefix"] == root


def test_slice_follows_the_key_recorded_in_part_metadata_beyond_the_index_cap(store):
    sha = "9" * 40
    part = f"parts/{sha}/clip"
    slice_key = part + "/p1s/slices/deadbeefcafe/job.gcode.3mf"
    store.put(part + "/model.glb", b"glTF")
    store.put(part + "/meta.json", json.dumps({"slice": {"printer": "p1s", "key": slice_key}}).encode())
    store.put(slice_key, b"gcode archive")
    for i in range(5):
        store.put(f"blobs/aa/{i}", b"x")
    browser = StoreBrowser(store, max_objects=2)
    assert len(browser._scan().objects) == 2  # blobs/ is filtered before the cap
    result = browser.slices_for(part + "/model.glb")
    assert [row["key"] for row in result["found"]] == [slice_key]
    assert result["found"][0]["source"] == "metadata"


def test_local_store_read_cannot_escape_the_root(store, tmp_path):
    from materialize.storage import OverlayStore

    (tmp_path / "secret.txt").write_bytes(b"SECRET")
    for target in (store, OverlayStore(store, {})):
        with pytest.raises(CommandError):
            target.read("../secret.txt")


def test_ambiguous_short_ref_raises_instead_of_picking_the_newest(store):
    first, second = "abcdef0" + "a" * 33, "abcdef0" + "b" * 33
    for sha, data in ((first, b"A"), (second, b"B")):
        store.put(f"parts/{sha}/carriage/model.glb", data)
    browser = StoreBrowser(store)
    with pytest.raises(ObjectMissing, match="ambiguous"):
        browser.part("carriage", "abcdef0")
    assert browser.part("carriage", second)["revision"]["commit"] == second
    assert browser.part("carriage", "abcdef0a")["revision"]["commit"] == first


def test_commit_root_with_two_assemblies_asks_for_a_choice(store):
    sha = "7" * 40
    for name in ("scope", "stand"):
        store.put(f"parts/{sha}/{name}/clip/model.glb", b"glTF")
        store.put(f"parts/{sha}/{name}/view.json", json.dumps({"parts": [
            {"id": "clip", "mesh": "clip/model.glb"}]}).encode())
        store.put(f"parts/{sha}/{name}/placement.json", b'{"placements": []}')
    with pytest.raises(CommandError, match="scope, stand"):
        StoreBrowser(store).assembly(f"parts/{sha}")


def test_local_put_if_absent_refuses_a_planted_symlink(store, tmp_path):
    victim = store.root / "parts" / "victim"
    victim.mkdir(parents=True)
    scope = store.root / "annotations" / "v1"
    scope.mkdir(parents=True)
    (scope / "scope").symlink_to(victim, target_is_directory=True)
    with pytest.raises(CommandError, match="symlink"):
        store.put_if_absent("annotations/v1/scope/planted.json", b"{}")
    assert not (victim / "planted.json").exists()
    store.put_if_absent("annotations/v1/other/ok.json", b"{}")


def test_root_level_slice_key_does_not_raise(store):
    store.put("job.gcode.3mf", b"gcode archive")
    store.put("clip/model.glb", b"glTF")
    store.put("clip/meta.json", json.dumps({"slice": {"printer": "p1s", "key": "job.gcode.3mf"}}).encode())
    result = StoreBrowser(store).slices_for("clip/model.glb")
    row = next(row for row in result["found"] if row["key"] == "job.gcode.3mf")
    assert row["source"] == "metadata" and row["slice_id"] is None


def test_home_joins_history_rows_by_snapshot_prefix(store):
    sha = "5" * 40
    for repo in ("alpha", "beta"):
        snap = f"history/{repo}/snapshots/{sha}"
        store.put(snap + "/projects/scope/clip/model.stl", b"stl")
        store.put(f"cad/history/{repo}/index.json", json.dumps({"snapshots": [
            {"sha": sha, "prefix": snap, "track": "assembly", "subject": f"from {repo}"}]}).encode())
    entries = {entry["prefix"]: entry for group in StoreBrowser(store).home()["groups"] for entry in group["entries"]}
    assert entries[f"history/alpha/snapshots/{sha}"]["subject"] == "from alpha"
    assert entries[f"history/beta/snapshots/{sha}"]["subject"] == "from beta"


def test_exact_legacy_folder_does_not_hide_a_full_sha_with_the_same_prefix(store):
    short, full = "abcdef0", "abcdef0" + "c" * 33
    store.put(f"parts/{short}/carriage/model.glb", b"LEGACY")
    store.put(f"parts/{full}/carriage/model.glb", b"FULL")
    browser = StoreBrowser(store)
    with pytest.raises(ObjectMissing, match="ambiguous"):
        browser.part("carriage", short)
    assert browser.part("carriage", full)["revision"]["commit"] == full
    assert browser.part("carriage", "abcdef0c")["revision"]["commit"] == full


def test_one_index_keeps_each_track_row_for_a_shared_sha(store):
    sha = "6" * 40
    rows = []
    for track in ("assembly", "phase1"):
        snap = f"history/alpha/snapshots/{sha}" if track == "assembly" else f"cad/v0/assembly/{sha}"
        store.put(snap + "/projects/scope/clip/model.stl", b"stl")
        rows.append({"sha": sha, "prefix": snap, "track": track, "subject": f"subject {track}"})
    store.put("cad/history/alpha/index.json", json.dumps({"snapshots": rows}).encode())
    entries = {entry["prefix"]: entry for group in StoreBrowser(store).home()["groups"] for entry in group["entries"]}
    assert entries[rows[0]["prefix"]]["subject"] == "subject assembly"
    assert entries[rows[1]["prefix"]]["subject"] == "subject phase1"


def test_rows_without_a_prefix_are_keyed_by_repo(store):
    sha = "4" * 40
    for repo in ("alpha", "beta"):
        store.put(f"history/{repo}/snapshots/{sha}/projects/scope/clip/model.stl", b"stl")
        store.put(f"cad/history/{repo}/index.json", json.dumps({"snapshots": [
            {"sha": sha, "track": "assembly", "subject": f"from {repo}"}]}).encode())
    entries = {entry["prefix"]: entry for group in StoreBrowser(store).home()["groups"] for entry in group["entries"]}
    assert entries[f"history/alpha/snapshots/{sha}"]["subject"] == "from alpha"
    assert entries[f"history/beta/snapshots/{sha}"]["subject"] == "from beta"


def test_each_prefix_gets_its_own_scan_budget(store):
    sha = "8" * 40
    for i in range(12):
        store.put(f"cad/v0/junk/{i}", b"x")
    store.put(f"parts/{sha}/carriage/model.stl", b"stl")
    store.put(f"history/alpha/snapshots/{sha}/manifest.json", b"{}")
    browser = StoreBrowser(store, max_objects=3)
    scan = browser._scan()
    assert f"parts/{sha}/carriage/model.stl" in scan.objects
    assert f"history/alpha/snapshots/{sha}/manifest.json" in scan.objects
    assert sum(key.startswith("cad/") for key in scan.objects) == 3
    assert browser.part("carriage", sha)["revision"]["commit"] == sha


def test_published_assembly_lists_members_from_placement_json_alone(store):
    sha = "e" * 40
    root = f"parts/{sha}/demo_rig"
    store.put(root + "/placement.json", json.dumps({"schema": 1, "assembly": "demo_rig", "commit": sha, "placements": [
        {"id": "clip", "translation": [10, 20, 30], "rotation_deg": [0, 0, 90]},
        {"id": "clip", "instance": "b", "translation": [1, 2, 3], "rotation_deg": [0, 0, 0]},
        {"id": "screw", "translation": [5, 5, 5], "rotation_deg": [0, 0, 0]},
    ]}).encode())
    store.put(f"parts/{sha}/clip/model.stl", b"stl")
    store.put(f"parts/{sha}/clip/meta.json", b"{}")
    browser = StoreBrowser(store)
    for prefix in (root, f"parts/{sha}"):
        result = browser.assembly(prefix)
        assert result["prefix"] == root
        parts = {part["id"]: part for part in result["parts"]}
        assert set(parts) == {"clip", "clip:b", "screw"}
        assert parts["clip"]["placement"]["source"] == "placement.json"
        assert parts["clip"]["placement"]["matrix"][12:] == [10, 20, 30, 1]
        assert parts["clip"]["placement"]["matrix"][:2] == pytest.approx([0, 1])  # 90 degrees about Z
        assert parts["clip:b"]["placement"]["matrix"][12:] == [1, 2, 3, 1]
        assert parts["clip"]["mesh_key"] == f"parts/{sha}/clip/model.stl"
        assert parts["clip"]["part_key"] == f"parts/{sha}/clip"
        # A member with no published folder is still listed, placed, and says why it has no mesh.
        assert parts["screw"]["mesh_key"] is None and parts["screw"]["part_key"] is None
        assert "No mesh published" in parts["screw"]["mesh_reason"]
        assert parts["screw"]["placement"]["matrix"][12:] == [5, 5, 5, 1]
        assert result["placement"]["unplaced"] == []


def test_history_reads_by_sha_message_and_branches(store):
    sha, other = "a" * 40, "b" * 40
    snap = f"history/example-bucket/snapshots/{sha}"
    store.put(snap + "/manifest.json", b"{}")
    store.put(f"parts/{other}/clip/model.stl", b"stl")
    store.put("cad/history/example-bucket/index.json", json.dumps({"repo": "example-bucket", "by_sha": {
        sha: {"message": "Add clip\n\nlong body", "branches": ["main", "dev"], "prefix": snap + "/",
              "track": "assembly", "manifest_key": snap + "/manifest.json"},
        other: {"message": "Tune carriage", "branches": ["feature"]},
    }}).encode())
    browser = StoreBrowser(store)
    groups = {row["label"]: row for row in browser.home()["groups"]}
    entry = groups["history/example-bucket/snapshots"]["entries"][0]
    assert entry["subject"] == "Add clip" and entry["branch"] == "main, dev"
    published = next(row for label, row in groups.items() if label.startswith("parts")
                     for entry in row["entries"] if entry["prefix"] == f"parts/{other}")
    entry = next(entry for entry in published["entries"] if entry["prefix"] == f"parts/{other}")
    assert entry["subject"] == "Tune carriage" and entry["branch"] == "feature"


def test_exact_stored_root_opens_a_legacy_revision_that_shares_a_prefix(store):
    prefix = "abcdef0"
    full = prefix + "1" * 33
    for sha in (prefix, full):
        store.put(f"parts/{sha}/clip/model.glb", b"glb")
    browser = StoreBrowser(store)
    resolved = browser.resolve(f"parts/{prefix}/clip/model.glb")
    assert resolved["commit"] == prefix and resolved["root"] == f"parts/{prefix}"
    data = browser.part("clip", resolved["commit"], resolved["root"])
    assert data["revision"]["commit"] == prefix
    assert browser.part("clip", full, f"parts/{full}")["revision"]["commit"] == full
    with pytest.raises(ObjectMissing, match="ambiguous"):
        browser.part("clip", prefix)
    with pytest.raises(ObjectMissing, match="not found"):
        browser.part("clip", prefix, "parts/elsewhere")


def test_plate_revision_carries_its_location_so_the_picker_can_read_a_root(store):
    sha = "c" * 40
    plate = f"cad/v0/assembly/{sha}/prints/plates/01/plate.gcode.3mf"
    store.put(plate, b"gcode archive")
    resolved = StoreBrowser(store).resolve(plate)
    assert resolved["part"] is None and resolved["default_tab"] == "slice"
    assert resolved["revision"]["locations"] == [
        {"layout": "L2", "commit": sha, "track": "assembly", "root": f"cad/v0/assembly/{sha}"}]


def test_part_root_must_belong_to_the_requested_commit(store):
    prefix = "abcdef0"
    full = prefix + "1" * 33
    for sha in (prefix, full):
        store.put(f"parts/{sha}/clip/model.glb", sha.encode())
    browser = StoreBrowser(store)
    with pytest.raises(ObjectMissing, match="not found"):
        browser.part("clip", full, f"parts/{prefix}")
    assert browser.part("clip", prefix, f"parts/{prefix}")["revision"]["commit"] == prefix


def test_truncated_prefixes_are_reported_and_searched_text_is_current(store):
    for i in range(6):
        store.put(f"cad/v0/junk/{i}", b"x")
    store.put("parts/" + "7" * 40 + "/clip/model.stl", b"stl")
    browser = StoreBrowser(store, max_objects=3)
    assert browser.home()["truncated"] == ["cad/v0/"]
    searched = browser.part("clip")["searched"][0]
    assert "up to 3 objects per prefix" in searched and "truncated: cad/v0/" in searched
    assert "20,000" not in searched
    assert StoreBrowser(store).home()["truncated"] == []


def test_just_published_assembly_is_not_hidden_by_a_warm_index(store, monkeypatch):
    sha = "5" * 40
    store.put(f"parts/{sha}/clip/model.stl", b"stl")
    browser = StoreBrowser(store)
    browser.home()  # warm the index
    clock = {"now": 1000.0}
    monkeypatch.setattr("materialize.browse.monotonic", lambda: clock["now"])
    browser._cache.clear()
    browser.home()
    clock["now"] += 10
    root = f"parts/{sha}/scope"
    store.put(root + "/placement.json", json.dumps({"placements": [{"id": "clip", "translation": [0, 0, 0]}]}).encode())
    assert [part["id"] for part in browser.assembly(root)["parts"]] == ["clip"]
    assert len(browser._scan().objects) == 2  # one refresh, then cached again


def test_cache_does_not_hold_its_lock_while_loading_and_serves_stale_meanwhile(store, monkeypatch):
    import threading

    browser = StoreBrowser(store)
    started, release = threading.Event(), threading.Event()
    clock = {"now": 0.0}
    monkeypatch.setattr("materialize.browse.monotonic", lambda: clock["now"])
    browser._cached("k", lambda: "old")
    clock["now"] += 1000

    def slow():
        started.set()
        release.wait(5)
        return "new"

    worker = threading.Thread(target=lambda: browser._cached("k", slow))
    worker.start()
    assert started.wait(5)
    assert browser._cached("k", slow) == "old"  # stale value, no waiting on the loader
    assert browser._cache_lock.acquire(timeout=1)  # the shared lock is free during a load
    browser._cache_lock.release()
    release.set()
    worker.join(5)
    assert browser._cached("k", slow) == "new"


def test_malformed_sidecars_do_not_break_assembly_or_home(store):
    sha = "6" * 40
    root = f"parts/{sha}/scope"
    store.put(root + "/placement.json", json.dumps({"placements": 42}).encode())
    store.put(f"parts/{sha}/clip/model.stl", b"stl")
    store.put("cad/history/alpha/index.json", json.dumps({"by_sha": {
        sha: {"message": "ok", "branches": 42}}, "snapshots": [{"sha": sha, "branches": {"a": 1}}]}).encode())
    store.put("cad/history/beta/index.json", b'["not", "an", "object"]')
    browser = StoreBrowser(store)
    assert browser.assembly(root)["parts"] == []
    entry = next(row for group in browser.home()["groups"] for row in group["entries"] if row["prefix"] == f"parts/{sha}")
    assert entry["subject"] == "ok" and "branch" not in entry
    store.put(root + "/placement.json", b'["list"]')
    assert StoreBrowser(store).assembly(root)["parts"] == []


def test_bad_placement_member_ids_are_not_listed_and_unplaced_rows_keep_their_instance(store):
    sha = "4" * 40
    root = f"parts/{sha}/scope"
    store.put(f"parts/{sha}/clip/model.stl", b"stl")
    store.put(root + "/placement.json", json.dumps({"placements": [
        {"id": "../escape", "translation": [0, 0, 0]},
        {"id": "nested/clip", "translation": [0, 0, 0]},
        {"id": "", "translation": [0, 0, 0]},
        {"id": "clip", "instance": "a/b", "translation": [1, 0, 0]},
        {"id": "clip", "instance": "b"},
    ]}).encode())
    parts = StoreBrowser(store).assembly(root)["parts"]
    assert [part["id"] for part in parts] == ["clip", "clip:b"]
    assert parts[1]["placement"]["matrix"] is None and parts[1]["instance"] == "b"


def _clocked(monkeypatch, start=1000.0):
    clock = {"now": start}
    monkeypatch.setattr("materialize.browse.monotonic", lambda: clock["now"])
    return clock


def test_failed_forced_refresh_is_throttled_like_a_good_one(store, monkeypatch):
    clock = _clocked(monkeypatch)
    store.put("parts/" + "1" * 40 + "/clip/model.stl", b"stl")
    browser = StoreBrowser(store)
    browser.home()
    walks = Mock(side_effect=RuntimeError("listing failed"))
    monkeypatch.setattr(browser, "_objects", walks)
    clock["now"] += 6
    for _ in range(4):
        with pytest.raises(ObjectMissing, match="part not found"):
            browser.part("missing")
        clock["now"] += 0.5
    assert walks.call_count == 1  # one failed attempt, then the quiet period applies
    clock["now"] += 6
    with pytest.raises(ObjectMissing):
        browser.part("missing")
    assert walks.call_count == 2


def test_listing_failure_after_ttl_serves_the_stale_index(store, monkeypatch):
    clock = _clocked(monkeypatch)
    store.put("parts/" + "2" * 40 + "/clip/model.stl", b"stl")
    browser = StoreBrowser(store)
    before = browser.home()
    real_objects, walks = browser._objects, Mock(side_effect=RuntimeError("listing failed"))
    monkeypatch.setattr(browser, "_objects", walks)
    clock["now"] += 100  # well past the TTL
    assert before["stale"] is False
    for _ in range(3):
        after = browser.home()
        assert after["groups"] == before["groups"] and after["stale"] is True
    assert walks.call_count == 1
    clock["now"] += 6
    assert browser.home()["groups"] == before["groups"] and walks.call_count == 2
    monkeypatch.setattr(browser, "_objects", real_objects)
    clock["now"] += 6
    assert browser.home()["stale"] is False  # a good reload clears the flag
    with pytest.raises(RuntimeError):  # with nothing cached there is nothing to serve
        StoreBrowser(store)._cached("fresh", Mock(side_effect=RuntimeError("down")))


def test_commit_root_finds_a_child_assembly_published_after_the_index_was_cached(store, monkeypatch):
    clock = _clocked(monkeypatch)
    sha = "3" * 40
    store.put(f"parts/{sha}/clip/model.stl", b"stl")
    browser = StoreBrowser(store)
    browser.home()
    store.put(f"parts/{sha}/scope/placement.json",
              json.dumps({"placements": [{"id": "clip", "translation": [1, 2, 3]}]}).encode())
    clock["now"] += 6
    result = browser.assembly(f"parts/{sha}")
    assert result["prefix"] == f"parts/{sha}/scope" and [part["id"] for part in result["parts"]] == ["clip"]


def test_stale_callers_never_queue_behind_a_running_reload(store, monkeypatch):
    import threading

    clock = _clocked(monkeypatch)
    browser = StoreBrowser(store)
    browser._cached("k", lambda: "old")
    clock["now"] += 100
    started, release, loads = threading.Event(), threading.Event(), []

    def slow():
        loads.append(1)
        started.set()
        release.wait(5)
        return "new"

    worker = threading.Thread(target=lambda: browser._cached("k", slow))
    worker.start()
    assert started.wait(5)
    results = []
    callers = [threading.Thread(target=lambda: results.append(browser._cached("k", slow))) for _ in range(8)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(2)  # would hang until release if any caller waited on the loader
    assert results == ["old"] * 8 and len(loads) == 1
    release.set()
    worker.join(5)


def test_cad_truncation_label_does_not_claim_namespaces(store, monkeypatch):
    store.put("parts/" + "9" * 40 + "/clip/model.stl", b"stl")
    browser = StoreBrowser(store)
    real = store.list_folder
    monkeypatch.setattr(store, "list_folder", lambda prefix, limit, cursor: (
        *real(prefix, limit, cursor)[:2], "next") if prefix == "cad/" else real(prefix, limit, cursor))
    assert browser.home()["truncated"] == ["cad/ (only the first 500 entries were listed)"]


def test_quiet_period_starts_when_a_slow_load_finishes(store, monkeypatch):
    clock = _clocked(monkeypatch)
    browser = StoreBrowser(store)
    browser._cached("k", lambda: "old")
    clock["now"] += 100
    loads = []

    def slow():
        loads.append(1)
        clock["now"] += 6  # a scan longer than the quiet period
        return "new"

    assert browser._cached("k", slow, refresh=True) == "new"
    assert browser._cached("k", slow, refresh=True) == "new" and len(loads) == 1
    clock["now"] += 6
    browser._cached("k", slow, refresh=True)
    assert len(loads) == 2


def test_all_identity_placement_falls_back_to_the_plan_layout(store):
    sha = "d" * 40
    identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
    root = f"parts/{sha}/demo_rig"
    store.put(root + "/placement.json", json.dumps({"backfill": {"source": "bundle, identity"}, "placements": [
        {"id": "clip_A", "transform": identity}, {"id": "clip_B", "transform": identity},
        {"id": "base", "transform": identity}]}).encode())
    for name in ("clip", "base"):
        store.put(f"parts/{sha}/{name}/model.glb", b"glb")
    store.put(f"plans/{sha}/plan.expanded.json", json.dumps({"parts": [
        {"id": "clip", "placement": [{"instance": "a", "translation": [10, 0, 0]},
                                      {"instance": "b", "translation": [-10, 0, 0]}]},
        {"id": "base", "placement": {"translation": [0, 0, -5]}}]}).encode())
    for prefix in (root, f"parts/{sha}"):
        result = StoreBrowser(store).assembly(prefix)
        parts = {part["id"]: part for part in result["parts"]}
        assert set(parts) == {"clip:a", "clip:b", "base"}
        assert parts["clip:a"]["placement"]["matrix"][12:] == [10, 0, 0, 1]
        assert parts["clip:b"]["placement"]["matrix"][12:] == [-10, 0, 0, 1]
        assert parts["base"]["placement"]["source"] == "plan"
        banner = result["placement"]["banner"]
        assert banner.startswith("placement.json holds no usable positions (3 rows, 2 of them match no published")
        assert "The plan layout is used." in banner and "may differ" not in banner
        assert result["placement"]["fallback_commit"] is None
    # With no plan at all the members are unplaced and the banner says so, rather than drawing a pile.
    other = "e" * 40
    store.put(f"parts/{other}/demo_rig/placement.json", json.dumps({"backfill": {}, "placements": [
        {"id": "a", "transform": identity}, {"id": "b", "transform": identity}]}).encode())
    store.put(f"parts/{other}/a/model.glb", b"glb")
    result = StoreBrowser(store).assembly(f"parts/{other}/demo_rig")
    assert result["placement"]["mode"] == "none"
    assert "No plan layout was found." in result["placement"]["banner"]
    assert "The plan layout is used" not in result["placement"]["banner"]
    assert [part["placement"]["matrix"] for part in result["parts"]] == [None]


def test_one_real_position_keeps_placement_json_authoritative(store):
    sha = "f" * 40
    identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
    root = f"parts/{sha}/demo_rig"
    store.put(root + "/placement.json", json.dumps({"placements": [
        {"id": "clip", "transform": identity}, {"id": "base", "translation": [0, 0, -5]}]}).encode())
    for name in ("clip", "base"):
        store.put(f"parts/{sha}/{name}/model.glb", b"glb")
    result = StoreBrowser(store).assembly(root)
    assert "holds no positions" not in result["placement"]["banner"]
    assert {part["id"]: part["placement"]["source"] for part in result["parts"]} == {
        "clip": "placement.json", "base": "placement.json"}


def test_real_all_origin_publish_keeps_its_placement_json_members(store):
    sha = "a" * 40
    identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
    root = f"parts/{sha}/demo_rig"
    store.put(root + "/placement.json", json.dumps({"schema": 1, "placements": [
        {"id": "clip", "instance": "a", "transform": identity},
        {"id": "clip", "instance": "b", "transform": identity}]}).encode())
    for name in ("clip", "unrelated"):
        store.put(f"parts/{sha}/{name}/model.glb", b"glb")
    result = StoreBrowser(store).assembly(root)
    assert [part["id"] for part in result["parts"]] == ["clip:a", "clip:b"]  # no unrelated/, instances kept
    assert "no usable positions" not in result["placement"]["banner"]


def _plan_doc(offset):
    return json.dumps({"parts": [{"id": "clip", "placement": {"translation": [offset, 0, 0]}}]}).encode()


def _flat_assembly(store, sha, sha256=None):
    identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
    record = {"backfill": {}, "placements": [{"id": "x", "transform": identity}, {"id": "y", "transform": identity}]}
    if sha256:
        record["plan"] = {"path": "plan/p.json", "sha256": sha256}
    store.put(f"parts/{sha}/scope/placement.json", json.dumps(record).encode())
    store.put(f"parts/{sha}/clip/model.glb", b"glb")
    return StoreBrowser(store).assembly(f"parts/{sha}/scope")


def test_plans_fallback_prefers_the_same_commit_over_a_newer_other_plan(store):
    sha, other = "b" * 40, "c" * 40
    store.put(f"plans/{sha}/p.expanded.json", _plan_doc(1))
    store.put(f"plans/{other}/p.expanded.json", _plan_doc(2))
    os.utime(store.root / f"plans/{sha}/p.expanded.json", (100, 100))
    os.utime(store.root / f"plans/{other}/p.expanded.json", (900, 900))
    result = _flat_assembly(store, sha)
    assert result["parts"][0]["placement"]["matrix"][12] == 1
    assert result["placement"]["fallback_commit"] is None and "may differ" not in result["placement"]["banner"]


def test_plans_fallback_from_another_commit_is_flagged_with_that_commit(store):
    sha, other = "d" * 40, "e" * 40
    store.put(f"plans/{other}/p.expanded.json", _plan_doc(2))
    result = _flat_assembly(store, sha)
    assert result["parts"][0]["placement"]["matrix"][12] == 2
    assert result["placement"]["fallback_commit"] == other
    assert f"Placement plan from commit {other} may differ" in result["placement"]["banner"]


def test_unversioned_plan_is_matched_by_recorded_sha256_or_named_by_content_sha(store):
    import hashlib

    sha = "f" * 40
    first, second = _plan_doc(1), _plan_doc(2)
    store.put("plans/v0/a.expanded.json", first)
    store.put("plans/v0/b.expanded.json", second)
    os.utime(store.root / "plans/v0/a.expanded.json", (100, 100))
    os.utime(store.root / "plans/v0/b.expanded.json", (900, 900))
    exact = _flat_assembly(store, sha, hashlib.sha256(first).hexdigest())
    assert exact["parts"][0]["placement"]["matrix"][12] == 1 and exact["placement"]["fallback_commit"] is None
    other = "9" * 40
    guess = _flat_assembly(store, other)  # no recorded sha256: newest file, named by its content sha
    assert guess["parts"][0]["placement"]["matrix"][12] == 2
    label = "sha256:" + hashlib.sha256(second).hexdigest()[:12]
    assert guess["placement"]["fallback_commit"] == label
    assert f"Placement plan from {label} may differ" in guess["placement"]["banner"]


def test_plan_instances_are_validated_like_placement_ids(store):
    sha = "8" * 40
    store.put(f"parts/{sha}/clip/model.glb", b"glb")
    store.put(f"plans/{sha}/p.expanded.json", json.dumps({"parts": [{"id": "clip", "placement": [
        {"instance": "../../x", "translation": [1, 0, 0]}, {"instance": "ok", "translation": [2, 0, 0]}]}]}).encode())
    result = StoreBrowser(store).assembly(f"parts/{sha}")
    assert [part["id"] for part in result["parts"]] == ["clip", "clip:ok"]
