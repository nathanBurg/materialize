"""Pull and ls round-trip published parts and commit snapshots."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from materialize.cli import main
from materialize.meta import sha256_bytes
from materialize.storage import LocalStore


SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"
BODY = b"solid-bytes"
GCODE = b"gcode-bytes"


def test_pull_verifies_a_part_and_a_slice(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["ls"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["parts"][0]["name"] == "clip"
    assert listed["parts"][0]["slices"][0]["printer"] == "x1c"
    assert main(["pull", "clip", "--sha", SHA[:12], "--printer", "x1c", "--out", str(tmp_path / "out")]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["sha"] == SHA
    assert (tmp_path / "out" / "model.3mf").read_bytes() == BODY
    assert (tmp_path / "out" / "mount" / "model.glb").read_bytes() == b"glb"
    assert (tmp_path / "out" / "x1c" / "slices" / SHA[:12] / "job.gcode.3mf").read_bytes() == GCODE


def test_pull_fails_loudly_on_a_hash_mismatch(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    key = root / "parts" / SHA / "clip" / "model.3mf"
    key.write_bytes(b"tampered")
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", SHA, "--out", str(tmp_path / "out")]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "sha256 mismatch" in payload["error"]
    assert not (tmp_path / "out").exists()
    assert list(tmp_path.glob(".out.*")) == []


def test_pull_snapshot_checks_manifest_and_history_index(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    store = LocalStore(root)
    blob = b"\x00\xffclip"
    digest = sha256_bytes(blob)
    manifest = {
        "commit": SHA,
        "files": [{"path": "clip.3mf", "size": len(blob), "sha256": digest}],
    }
    raw = (json.dumps(manifest) + "\n").encode()
    store.put(f"snapshots/{SHA}/manifest.json", raw)
    store.put(f"snapshots/{SHA}/clip.3mf", blob)
    store.put(f"snapshots/{SHA}/commit_meta.json", b'{"message":"add clip"}\n')
    index = {
        "repo": "example",
        "snapshots": [{"sha": SHA, "prefix": f"snapshots/{SHA}", "subject": "add clip"}],
    }
    index_raw = (json.dumps(index) + "\n").encode()
    store.put("cad/history/index.json", index_raw)
    store.put("cad/history/index.json.sha256", (sha256_bytes(index_raw) + "\n").encode())
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["ls"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["snapshots"][0]["sha"] == SHA
    assert listed["snapshots"][0]["subject"] == "add clip"
    assert main(["pull", "--snapshot", SHA, "--out", str(tmp_path / "snap")]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "manifest.json"
    assert (tmp_path / "snap" / "clip.3mf").read_bytes() == blob
    assert hashlib.sha256((tmp_path / "snap" / "clip.3mf").read_bytes()).hexdigest() == digest


def test_ls_reads_history_from_the_config_project(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    store = LocalStore(root)
    project = tmp_path / "example-bucket-hw"
    nested = project / "parts"
    nested.mkdir(parents=True)
    (project / "materialize.toml").write_text(
        '[storage]\nbackend = "local"\nrepo = "example-bucket-hw"\n',
        encoding="utf-8",
    )
    index = {
        "snapshots": [{"sha": SHA, "prefix": f"snapshots/{SHA}", "subject": "from config"}],
    }
    index_raw = (json.dumps(index) + "\n").encode()
    store.put("cad/history/example-bucket-hw/index.json", index_raw)
    store.put(
        "cad/history/example-bucket-hw/index.json.sha256",
        (sha256_bytes(index_raw) + "\n").encode(),
    )
    _use_local(monkeypatch, root)
    monkeypatch.chdir(nested)
    assert main(["ls"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["snapshots"][0]["subject"] == "from config"


@pytest.mark.parametrize("kind", ["traversal", "absolute", "backslash"])
def test_pull_snapshot_refuses_unsafe_history_prefix(tmp_path, monkeypatch, capsys, kind):
    root = tmp_path / "store"
    escaped = tmp_path / "escaped"
    escaped.mkdir()
    (escaped / "clip.3mf").write_bytes(BODY)
    manifest = {"commit": SHA, "files": [{"path": "clip.3mf", "sha256": sha256_bytes(BODY)}]}
    (escaped / "manifest.json").write_text(json.dumps(manifest))
    prefix = {"traversal": "../escaped", "absolute": str(escaped), "backslash": r"..\escaped"}[kind]
    index = {"snapshots": [{"sha": SHA, "prefix": prefix}]}
    LocalStore(root).put("cad/history/example/index.json", json.dumps(index).encode())
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "materialize.toml").write_text('[storage]\nrepo = "example"\n')

    out = tmp_path / "out"
    assert main(["pull", "--snapshot", SHA, "--out", str(out)]) == 1
    assert "invalid snapshot prefix" in json.loads(capsys.readouterr().out)["error"]
    assert not (out / "clip.3mf").exists()


def test_history_sidecar_mismatch_fails(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    store = LocalStore(root)
    store.put("cad/history/index.json", b'{"snapshots":[]}\n')
    store.put("cad/history/index.json.sha256", b"0000000000000000000000000000000000000000000000000000000000000000\n")
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["ls"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert "sha256 sidecar" in payload["error"]


def test_pull_refuses_a_path_that_escapes(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    store = LocalStore(root)
    meta = {"files": {"../secret": {"sha256": sha256_bytes(b"nope"), "bytes": 4}}}
    store.put(f"parts/{SHA}/clip/meta.json", json.dumps(meta).encode())
    store.put(f"parts/{SHA}/secret", b"nope")
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", SHA, "--out", str(tmp_path / "out")]) == 1
    assert "refusing path" in json.loads(capsys.readouterr().out)["error"]
    assert not (tmp_path / "secret").exists()


def test_failed_pull_keeps_an_existing_directory(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    key = root / "parts" / SHA / "clip" / "model.3mf"
    key.write_bytes(b"tampered")
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("keep", encoding="utf-8")
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", SHA, "--out", str(out)]) == 1
    assert (out / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not (out / "model.3mf").exists()
    assert not (out / "meta.json").exists()


def test_sha_must_be_hex(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", "../not-hex", "--out", str(tmp_path / "out")]) == 1
    assert "hexadecimal" in json.loads(capsys.readouterr().out)["error"]
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "not-hex").exists()


def test_snapshot_cross_checks_manifest_against_files_json(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    store = LocalStore(root)
    blob = b"clip-bytes"
    digest = sha256_bytes(blob)
    manifest = {"commit": SHA, "files": [{"path": "clip.3mf", "size": len(blob), "sha256": digest}]}
    files = {"commit": SHA, "files": [{"path": "clip.3mf", "size": len(blob), "sha256": "ab" * 32, "git_blob_sha": "cd" * 20}]}
    store.put(f"snapshots/{SHA}/manifest.json", (json.dumps(manifest) + "\n").encode())
    store.put(f"snapshots/{SHA}/files.json", (json.dumps(files) + "\n").encode())
    store.put(f"snapshots/{SHA}/clip.3mf", blob)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "--snapshot", SHA, "--out", str(tmp_path / "snap")]) == 1
    assert "disagree" in json.loads(capsys.readouterr().out)["error"]
    assert not (tmp_path / "snap").exists()
    files["files"][0]["sha256"] = digest
    store.put(f"snapshots/{SHA}/files.json", (json.dumps(files) + "\n").encode())
    assert main(["pull", "--snapshot", SHA, "--out", str(tmp_path / "snap")]) == 0
    assert (tmp_path / "snap" / "clip.3mf").read_bytes() == blob


def test_custom_parts_prefix_is_what_pull_and_ls_read(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    store = LocalStore(root)
    prefix = f"cad/parts/{SHA}/clip"
    meta = {"part": "clip", "files": {"model.3mf": {"sha256": sha256_bytes(BODY), "bytes": len(BODY)}}}
    store.put(f"{prefix}/meta.json", json.dumps(meta).encode())
    store.put(f"{prefix}/model.3mf", BODY)
    _use_local(monkeypatch, root)
    monkeypatch.setenv("MATERIALIZE_PARTS_PREFIX", "cad/parts")
    monkeypatch.chdir(tmp_path)
    assert main(["ls"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["parts"][0]["name"] == "clip"
    assert main(["pull", "clip", "--sha", SHA, "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "model.3mf").read_bytes() == BODY


def test_s3_slice_key_cannot_escape_the_output_directory(tmp_path, monkeypatch, capsys):
    pytest.importorskip("moto")
    from moto import mock_aws

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MATERIALIZE_STORAGE", "s3")
    monkeypatch.setenv("S3_BUCKET", "widgets")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    version = "abc123abc123"
    meta = {"part": "clip", "files": {"model.3mf": {"sha256": sha256_bytes(BODY), "bytes": len(BODY)}}}
    slice_meta = {"files": {}}
    with mock_aws():
        import boto3

        client = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test-key",
            aws_secret_access_key="test-secret",
        )
        client.create_bucket(Bucket="widgets")
        client.put_object(Bucket="widgets", Key=f"parts/{SHA}/clip/meta.json", Body=json.dumps(meta).encode())
        client.put_object(Bucket="widgets", Key=f"parts/{SHA}/clip/model.3mf", Body=BODY)
        client.put_object(
            Bucket="widgets",
            Key=f"parts/{SHA}/clip/../slices/{version}/meta.json",
            Body=json.dumps(slice_meta).encode(),
        )
        code = main(["pull", "clip", "--sha", SHA, "--slice", version, "--out", str(tmp_path / "out")])
        payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "refusing path" in payload["error"]
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "slices").exists()


def test_s3_pull_round_trip(tmp_path, monkeypatch, capsys):
    pytest.importorskip("moto")
    from moto import mock_aws

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MATERIALIZE_STORAGE", "s3")
    monkeypatch.setenv("S3_BUCKET", "widgets")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    meta = {"part": "clip", "files": {"model.3mf": {"sha256": sha256_bytes(BODY), "bytes": len(BODY)}}}
    with mock_aws():
        import boto3

        client = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test-key",
            aws_secret_access_key="test-secret",
        )
        client.create_bucket(Bucket="widgets")
        client.put_object(Bucket="widgets", Key=f"parts/{SHA}/clip/meta.json", Body=json.dumps(meta).encode())
        client.put_object(Bucket="widgets", Key=f"parts/{SHA}/clip/model.3mf", Body=BODY)
        assert main(["pull", "clip", "--sha", SHA, "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "model.3mf").read_bytes() == BODY


def test_pull_refuses_to_replace_a_checkout(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    checkout = tmp_path / "project"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (checkout / "README.md").write_text("keep\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", SHA, "--out", str(checkout)]) == 1
    assert ".git" in json.loads(capsys.readouterr().out)["error"]
    assert (checkout / ".git" / "HEAD").is_file()
    assert (checkout / "README.md").read_text(encoding="utf-8") == "keep\n"
    assert not (checkout / "model.3mf").exists()


def test_pull_replaces_only_a_previous_pull_directory(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "notes.txt").write_text("keep\n", encoding="utf-8")
    assert main(["pull", "clip", "--sha", SHA, "--out", str(occupied)]) == 1
    assert "not a previous pull" in json.loads(capsys.readouterr().out)["error"]
    assert (occupied / "notes.txt").read_text(encoding="utf-8") == "keep\n"
    assert not (occupied / "model.3mf").exists()

    fresh = tmp_path / "fresh"
    assert main(["pull", "clip", "--sha", SHA, "--out", str(fresh)]) == 0
    assert (tmp_path / ".fresh.materialize-pull").is_file()
    assert not (fresh / ".materialize-pull").exists()
    assert (fresh / "model.3mf").read_bytes() == BODY
    assert main(["pull", "clip", "--sha", SHA, "--out", str(fresh)]) == 0
    assert (fresh / "model.3mf").read_bytes() == BODY
    assert (tmp_path / ".fresh.materialize-pull").is_file()


def test_pull_keeps_a_payload_file_named_like_the_marker(tmp_path, monkeypatch):
    root = tmp_path / "store"
    _publish_part(root)
    marker = b"restored-marker\n"
    store = LocalStore(root)
    meta_key = f"parts/{SHA}/clip/meta.json"
    meta = json.loads(store.read(meta_key))
    meta["files"][".materialize-pull"] = {"sha256": sha256_bytes(marker), "bytes": len(marker)}
    store.put(meta_key, json.dumps(meta).encode())
    store.put(f"parts/{SHA}/clip/.materialize-pull", marker)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "fresh"
    assert main(["pull", "clip", "--sha", SHA, "--out", str(out)]) == 0
    assert (out / ".materialize-pull").read_bytes() == marker
    recorded = json.loads((tmp_path / ".fresh.materialize-pull").read_text(encoding="utf-8"))
    assert recorded["files"][".materialize-pull"] == sha256_bytes(marker)
    assert "model.3mf" in recorded["files"]


def test_pull_refuses_a_recreated_directory_with_the_old_marker(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "work" / "snap"
    assert main(["pull", "clip", "--sha", SHA, "--out", str(out)]) == 0
    assert (out / "model.3mf").read_bytes() == BODY
    capsys.readouterr()
    shutil.rmtree(out)
    out.mkdir()
    (out / "notes.txt").write_text("precious\n", encoding="utf-8")
    assert main(["pull", "clip", "--sha", SHA, "--out", str(out)]) == 1
    assert "not a previous pull" in json.loads(capsys.readouterr().out)["error"]
    assert (out / "notes.txt").read_text(encoding="utf-8") == "precious\n"
    assert not (out / "model.3mf").exists()


def test_pull_refuses_a_file_it_did_not_write(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "fresh"
    assert main(["pull", "clip", "--sha", SHA, "--out", str(out)]) == 0
    capsys.readouterr()
    (out / "notes.txt").write_text("precious\n", encoding="utf-8")
    assert main(["pull", "clip", "--sha", SHA, "--out", str(out)]) == 1
    assert "not a previous pull" in json.loads(capsys.readouterr().out)["error"]
    assert (out / "notes.txt").read_text(encoding="utf-8") == "precious\n"
    assert (out / "model.3mf").read_bytes() == BODY


def test_pull_refuses_a_git_file_before_moving(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    checkout = tmp_path / "project"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /x\n", encoding="utf-8")
    (checkout / "README.md").write_text("keep\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", SHA, "--out", str(checkout)]) == 1
    assert ".git" in json.loads(capsys.readouterr().out)["error"]
    assert (checkout / ".git").read_text(encoding="utf-8") == "gitdir: /x\n"
    assert (checkout / "README.md").read_text(encoding="utf-8") == "keep\n"
    assert not (checkout / "model.3mf").exists()
    assert list(tmp_path.glob(".project.bak.*")) == []


def test_pull_refuses_nested_git_before_moving(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    _publish_part(root)
    _use_local(monkeypatch, root)
    checkout = tmp_path / "project"
    nested = checkout / "vendor" / "lib"
    (nested / ".git").mkdir(parents=True)
    (nested / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (checkout / "README.md").write_text("keep\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["pull", "clip", "--sha", SHA, "--out", str(checkout)]) == 1
    assert ".git" in json.loads(capsys.readouterr().out)["error"]
    assert (nested / ".git" / "HEAD").read_text(encoding="utf-8").startswith("ref:")
    assert (checkout / "README.md").read_text(encoding="utf-8") == "keep\n"
    assert not (checkout / "model.3mf").exists()
    assert list(tmp_path.glob(".project.bak.*")) == []


def _publish_part(root: Path) -> None:
    store = LocalStore(root)
    meta = {
        "part": "clip",
        "kind": "assembly",
        "files": {
            "model.3mf": {"sha256": sha256_bytes(BODY), "bytes": len(BODY)},
            "mount/model.glb": {"sha256": sha256_bytes(b"glb"), "bytes": 3},
        },
    }
    prefix = f"parts/{SHA}/clip"
    store.put(f"{prefix}/meta.json", json.dumps(meta).encode())
    store.put(f"{prefix}/model.3mf", BODY)
    store.put(f"{prefix}/mount/model.glb", b"glb")
    slice_meta = {"files": {"job.gcode.3mf": {"sha256": sha256_bytes(GCODE), "bytes": len(GCODE)}}}
    slice_prefix = f"{prefix}/x1c/slices/{SHA[:12]}"
    store.put(f"{slice_prefix}/meta.json", json.dumps(slice_meta).encode())
    store.put(f"{slice_prefix}/job.gcode.3mf", GCODE)
    store.put(f"parts/{OTHER}/clip/meta.json", json.dumps({"files": {}}).encode())


def _use_local(monkeypatch, root: Path) -> None:
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(root))


def test_pull_legacy_short_snapshot_from_checksum_manifest(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "store"
    _use_local(monkeypatch, root)
    store = LocalStore(root)
    short = SHA[:7]
    base = f"snapshots/{short}"
    store.put(f"{base}/clip.3mf", BODY)
    store.put(f"{base}/manifest.sha256", f"{sha256_bytes(BODY)}  clip.3mf\n".encode())
    store.put(f"snapshots/{SHA}/commit_meta.json", b"{}")
    out = tmp_path / "pulled"
    assert main(["pull", "--snapshot", SHA, "--out", str(out)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["prefix"] == base
    assert result["source"] == "manifest.sha256"
    assert (out / "commit_meta.json").read_bytes() == b"{}"
    assert (out / "clip.3mf").read_bytes() == BODY
