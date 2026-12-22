"""Publish storage contracts using prepared job files and a local store."""

import json
from pathlib import Path

import pytest

from materialize import jobs
from materialize.errors import CommandError
from materialize.glb import IDENTITY
from materialize.meta import sha256_bytes
from materialize.publish import publish
from materialize.storage import LocalStore

SHA = "f" * 40


def test_assembly_publishes_plan_hash_and_placement(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", SHA)
    plan = tmp_path / "plan" / "asmspec.json"
    plan.parent.mkdir()
    plan.write_bytes(b'{"name":"scope"}\n')
    job = tmp_path / "job"
    jobs.create(job, "scope", "assembly.py", {})
    member = {"id": "frame", "mesh": "frame/model.glb", "transform": list(IDENTITY)}
    (job / "view.json").write_text(json.dumps({"kind": "assembly", "name": "scope", "parts": [member]}))
    (job / "frame").mkdir()
    (job / "frame" / "model.glb").write_bytes(b"mesh")
    store = LocalStore(tmp_path / "store")

    with pytest.raises(CommandError, match="assembly publish requires --plan"):
        publish(job, store, repo=tmp_path)
    assert store.read(f"parts/{SHA}/scope/placement.json") is None

    options = {"repo": tmp_path, "plan": Path("plan/asmspec.json")}
    result = publish(job, store, **options)
    assert result["prefix"] == f"parts/{SHA}/scope"
    key = f"{result['prefix']}/placement.json"
    payload = store.get(key)
    digest = sha256_bytes(plan.read_bytes())
    assert json.loads(payload) == {
        "schema": 1, "assembly": "scope", "commit": SHA,
        "plan": {"path": "plan/asmspec.json", "sha256": digest, "sha12": digest[:12]},
        "placements": [{"id": "frame", "transform": list(IDENTITY)}],
    }
    meta = json.loads(store.get(f"{result['prefix']}/meta.json"))
    assert meta["files"]["placement.json"]["sha256"] == sha256_bytes(payload)
    assert publish(job, store, **options) == result


def test_p1s_slice_reference_is_written_to_part_metadata_and_view(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", SHA)
    job = tmp_path / "job"
    manifest = jobs.create(job, "clip", "part.py", {})
    manifest.update(status="design_approved", slice={"printer": "p1s"})
    jobs.save(job, manifest)
    (job / "model.3mf").write_bytes(b"mesh")
    (job / "job.gcode.3mf").write_bytes(b"gcode")
    (job / "preview.png").write_bytes(b"preview")
    (job / "view.json").write_text(json.dumps({"kind": "part", "slice": None}))
    store = LocalStore(tmp_path / "store")

    result = publish(job, store, repo=tmp_path)
    digest = sha256_bytes(b"gcode")
    prefix = f"parts/{SHA}/clip/p1s/slices/{digest[:12]}"
    assert result["slice_prefix"] == prefix
    assert store.get(f"{prefix}/job.gcode.3mf") == b"gcode"
    assert store.get(f"{prefix}/preview.png") == b"preview"
    for filename in ("meta.json", "view.json"):
        doc = json.loads(store.get(f"parts/{SHA}/clip/{filename}"))
        assert doc["slice"] == {"printer": "p1s", "sha12": digest[:12], "key": f"{prefix}/job.gcode.3mf"}
