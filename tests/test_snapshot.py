"""Per-commit snapshots read git objects and do not delete remote bytes."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from materialize.cli import main
from materialize.errors import CommandError
from materialize.snapshot.backend import LocalExport, R2Export
from tests.test_backup import FakeS3
from materialize.snapshot.service import snapshot_commits

BINARY = bytes([0, 255, 254, 13, 10]) + b"3MF-binary" + bytes(range(256))
TRACKS = {"assembly": "cad/v0/assembly"}
AUTHOR_DATE = "2026-11-17T15:04:05-05:00"
COMMIT_DATE = "2026-11-17T20:04:05Z"


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    merged = os.environ.copy()
    merged.update(
        {
            "GIT_AUTHOR_NAME": "Nathan",
            "GIT_AUTHOR_EMAIL": "nathan@example.com",
            "GIT_COMMITTER_NAME": "Nathan",
            "GIT_COMMITTER_EMAIL": "nathan@example.com",
        }
    )
    if env:
        merged.update(env)
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        env=merged,
    )
    return result.stdout.decode()


def _init_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    _git(path, "config", "user.name", "Nathan")
    _git(path, "config", "user.email", "nathan@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.autocrlf", "false")
    return path


def _commit(repo: Path, name: str, data: bytes, message: str, author_date: str, commit_date: str) -> str:
    destination = repo / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    _git(repo, "add", "--", name)
    _git(
        repo,
        "commit",
        "-m",
        message,
        env={"GIT_AUTHOR_DATE": author_date, "GIT_COMMITTER_DATE": commit_date},
    )
    return _git(repo, "rev-parse", "HEAD").strip()


def _local_factory(root: Path):
    def factory(_track, _prefix):
        return LocalExport(root)

    return factory


def _snapshot(repo: Path, root: Path, commits: list[str], pull_request: int | None = None):
    return snapshot_commits(repo, commits, TRACKS, _local_factory(root), pull_request, ["."])


def test_snapshot_is_byte_exact_from_git_objects(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("export/\n")
    _git(repo, "add", "--", ".gitignore")
    _git(
        repo,
        "commit",
        "-m",
        "ignore export",
        env={"GIT_AUTHOR_DATE": AUTHOR_DATE, "GIT_COMMITTER_DATE": COMMIT_DATE},
    )
    sha = _commit(repo, "clip.3mf", BINARY, "add clip\n\nsecond line", "2026-11-17T15:05:05-05:00", "2026-11-17T20:05:05Z")
    (repo / "clip.3mf").write_bytes(b"worktree was edited")
    (repo / ".gitignore").write_text("edited\n")
    export = tmp_path / "export"
    result = _snapshot(repo, export, [sha], pull_request=15)
    assert result[0]["action"] == "uploaded"
    assert result[0]["key"] == f"cad/v0/assembly/{sha}/"
    assert len(sha) == 40
    folder = export / sha
    assert folder.is_dir()
    assert not (export / sha[:7]).exists()
    assert (folder / "clip.3mf").read_bytes() == BINARY
    assert (folder / ".gitignore").read_text() == "export/\n"
    blob = _git(repo, "rev-parse", f"{sha}:clip.3mf").strip()
    files = json.loads((folder / "files.json").read_text())
    assert files["commit"] == sha
    row = next(item for item in files["files"] if item["path"] == "clip.3mf")
    assert row == {
        "path": "clip.3mf",
        "size": len(BINARY),
        "sha256": hashlib.sha256(BINARY).hexdigest(),
        "git_blob_sha": blob,
    }
    manifest = (folder / "manifest.sha256").read_text()
    assert f"{row['sha256']}  clip.3mf\n" in manifest
    ignore_sha = hashlib.sha256(b"export/\n").hexdigest()
    assert manifest.startswith(f"{ignore_sha}  .gitignore\n")


def test_commit_meta_records_the_commit(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip\n\nsecond line", AUTHOR_DATE, COMMIT_DATE)
    export = tmp_path / "export"
    _snapshot(repo, export, [sha], pull_request=15)
    meta = json.loads((export / sha / "commit_meta.json").read_text())
    assert meta["sha"] == sha
    assert meta["parents"] == []
    assert meta["author_name"] == "Nathan"
    assert meta["author_email"] == "nathan@example.com"
    assert meta["author_date"] == _git(repo, "log", "-1", "--format=%aI", sha).strip()
    assert meta["commit_date"] == _git(repo, "log", "-1", "--format=%cI", sha).strip()
    assert "T" in meta["author_date"] and meta["author_date"][-3] == ":"
    assert "T" in meta["commit_date"]
    assert meta["message"] == _git(repo, "log", "-1", "--format=%B", sha)
    assert "branches" not in meta
    assert "pull_request" not in meta
    assert meta["track"] == "assembly"
    assert meta["prefix"] == "cad/v0/assembly"
    assert meta["files_prefix"] == f"cad/v0/assembly/{sha}"
    assert meta["diff"]["files_changed"] == 1
    assert meta["diff"]["insertions"] == 0
    assert meta["diff"]["deletions"] == 0
    assert meta["diff"]["name_status"] == [{"status": "A", "path": "clip.3mf"}]
    assert meta["message"].startswith("add clip\n\nsecond line")


def test_local_reupload_skips_and_refuses_to_replace(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    export = tmp_path / "export"
    first = _snapshot(repo, export, [sha])
    assert first[0]["uploaded"] > 0
    marker = export / sha / "commit_meta.json"
    stamp = marker.stat().st_mtime_ns
    second = _snapshot(repo, export, [sha])
    assert second[0]["action"] == "skipped"
    assert second[0]["uploaded"] == 0
    assert second[0]["skipped"] == first[0]["uploaded"]
    assert marker.stat().st_mtime_ns == stamp
    planted = export / sha / "clip.3mf"
    original = planted.read_bytes()
    planted.write_bytes(b"different")
    with pytest.raises(Exception, match="different bytes"):
        _snapshot(repo, export, [sha])
    assert planted.read_bytes() == b"different"
    planted.write_bytes(original)


def test_backfill_is_topological_and_skips_a_complete_commit(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    first = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    second = _commit(
        repo,
        "part.py",
        b"part = 1\n",
        "add part",
        "2026-11-17T16:00:00-05:00",
        "2026-11-17T21:00:00Z",
    )
    _git(repo, "mv", "part.py", "body.py")
    _git(
        repo,
        "commit",
        "-m",
        "rename part",
        env={
            "GIT_AUTHOR_DATE": "2026-11-17T17:00:00-05:00",
            "GIT_COMMITTER_DATE": "2026-11-17T22:00:00Z",
        },
    )
    third = _git(repo, "rev-parse", "HEAD").strip()
    export = tmp_path / "export"
    _snapshot(repo, export, [second])
    order = [line for line in _git(repo, "rev-list", "--reverse", "--topo-order", "HEAD").splitlines() if line]
    assert order == [first, second, third]
    results = _snapshot(repo, export, order)
    assert [item["sha"] for item in results] == order
    assert [item["action"] for item in results] == ["uploaded", "skipped", "uploaded"]
    renamed = json.loads((export / third / "commit_meta.json").read_text())
    assert renamed["parents"] == [second]
    assert renamed["diff"]["name_status"] == [{"status": "R100", "path": "body.py", "old_path": "part.py"}]
    again = _snapshot(repo, export, order)
    assert [item["action"] for item in again] == ["skipped", "skipped", "skipped"]


def test_backfill_legacy_short_sha_adds_only_metadata(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    export = tmp_path / "seed"
    _snapshot(repo, export, [sha])
    legacy = tmp_path / "legacy" / sha[:7]
    legacy.mkdir(parents=True)
    source = export / sha
    for path in source.rglob("*"):
        if not path.is_file() or path.name == "commit_meta.json":
            continue
        target = legacy / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    extra = legacy / "notes.txt"
    extra.write_bytes(b"leave me")
    results = _snapshot(repo, tmp_path / "legacy", [sha])
    assert results[0]["action"] == "metadata"
    assert results[0]["files_prefix"] == f"cad/v0/assembly/{sha[:7]}"
    full = tmp_path / "legacy" / sha
    assert sorted(path.name for path in full.iterdir()) == ["commit_meta.json"]
    assert (legacy / "clip.3mf").read_bytes() == BINARY
    assert extra.read_bytes() == b"leave me"
    meta = json.loads((full / "commit_meta.json").read_text())
    assert meta["files_prefix"] == f"cad/v0/assembly/{sha[:7]}"
    assert not (legacy / "commit_meta.json").exists()
    second = _snapshot(repo, tmp_path / "legacy", [sha])
    assert second[0]["action"] == "skipped"
    assert second[0]["uploaded"] == 0


def test_cli_local_export_and_hook(tmp_path, capsys):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    export = tmp_path / "export"
    code = main(
        [
            "snapshot",
            "--repo",
            str(repo),
            "--commit",
            "HEAD",
            "--track",
            "assembly",
            "--map",
            "assembly=cad/v0/assembly",
            "--map",
            "fluorescence=cad/v1/fluorescence",
            "--backend",
            "local",
            "--include",
            ".",
            "--export-dir",
            str(export),
            "--pr",
            "8",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["commits"][0]["sha"] == sha
    assert payload["commits"][0]["key"].endswith(f"/{sha}/")
    assert (export / sha / "clip.3mf").read_bytes() == BINARY

    blocked = repo / ".git" / "hooks" / "post-commit"
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("#!/bin/sh\necho foreign\n")
    blocked.chmod(0o755)
    code = main(
        [
            "snapshot",
            "install-hook",
            "--repo",
            str(repo),
            "--track",
            "assembly",
            "--map",
            "assembly=cad/v0/assembly",
            "--backend",
            "local",
            "--include",
            ".",
            "--export-dir",
            str(export),
        ]
    )
    assert code == 1
    assert "foreign" in blocked.read_text()
    blocked.unlink()

    code = main(
        [
            "snapshot",
            "install-hook",
            "--repo",
            str(repo),
            "--track",
            "assembly",
            "--map",
            "assembly=cad/v0/assembly",
            "--backend",
            "local",
            "--include",
            ".",
            "--export-dir",
            str(export),
            "--pr",
            "8",
        ]
    )
    assert code == 0
    hook = repo / ".git" / "hooks" / "post-commit"
    assert hook.stat().st_mode & 0o111
    hook_text = hook.read_text()
    assert "materialize-snapshot-hook" in hook_text
    assert "MATERIALIZE_PYTHON" in hook_text
    assert sys.executable not in hook_text
    assert "--if-enabled" in hook_text
    other = tmp_path / "hook-export"
    config = json.loads((repo / ".git" / "materialize-snapshot.json").read_text())
    config["export_dir"] = str(other)
    (repo / ".git" / "materialize-snapshot.json").write_text(json.dumps(config))
    env = os.environ.copy()
    env["MATERIALIZE_PYTHON"] = sys.executable
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    subprocess.run([str(hook)], cwd=repo, check=True, capture_output=True, env=env)
    assert (other / sha / "clip.3mf").read_bytes() == BINARY


def _r2_env(monkeypatch):
    monkeypatch.setenv("R2_ACCOUNT_ID", "abc123")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("R2_BUCKET", "example-bucket")


def test_r2_upload_is_idempotent_and_never_deletes(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    client = FakeS3()
    client.put_object(Bucket="example-bucket", Key="cad/v0/assembly/keep.txt", Body=b"keep")
    puts = {"n": 0}
    original = client.put_object

    def counted(**kwargs):
        puts["n"] += 1
        return original(**kwargs)

    client.put_object = counted
    backend = R2Export(client, "example-bucket", "cad/v0/assembly")

    def factory(_track, _prefix):
        return backend

    first = snapshot_commits(repo, [sha], TRACKS, factory, None, ["."])
    assert first[0]["action"] == "uploaded"
    assert puts["n"] == first[0]["uploaded"]
    stored = client.get_object(Bucket="example-bucket", Key=f"cad/v0/assembly/{sha}/clip.3mf")
    assert stored["Body"].read() == BINARY
    assert stored["ContentLength"] == len(BINARY)
    etag = client.head_object(Bucket="example-bucket", Key=f"cad/v0/assembly/{sha}/clip.3mf")["ETag"]
    listed = client.list_objects_v2(Bucket="example-bucket", Prefix=f"cad/v0/assembly/{sha}/")
    names = {item["Key"].rsplit("/", 1)[-1] for item in listed["Contents"]}
    assert {"clip.3mf", "files.json", "manifest.sha256", "commit_meta.json"} <= names
    second = snapshot_commits(repo, [sha], TRACKS, factory, None, ["."])
    assert second[0]["action"] == "skipped"
    assert second[0]["uploaded"] == 0
    assert puts["n"] == first[0]["uploaded"]
    assert client.head_object(Bucket="example-bucket", Key=f"cad/v0/assembly/{sha}/clip.3mf")["ETag"] == etag
    assert client.get_object(Bucket="example-bucket", Key="cad/v0/assembly/keep.txt")["Body"].read() == b"keep"


def test_r2_backfill_keeps_legacy_short_prefix(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    seed = tmp_path / "seed"
    _snapshot(repo, seed, [sha])
    client = FakeS3()
    for path in (seed / sha).rglob("*"):
        if not path.is_file() or path.name == "commit_meta.json":
            continue
        rel = path.relative_to(seed / sha).as_posix()
        client.put_object(
            Bucket="example-bucket",
            Key=f"cad/v0/assembly/{sha[:7]}/{rel}",
            Body=path.read_bytes(),
        )
    backend = R2Export(client, "example-bucket", "cad/v0/assembly")
    results = snapshot_commits(repo, [sha], TRACKS, lambda _t, _p: backend, 4)
    assert results[0]["action"] == "metadata"
    full_key = f"cad/v0/assembly/{sha}/clip.3mf"
    with pytest.raises(Exception):
        client.head_object(Bucket="example-bucket", Key=full_key)
    legacy = client.get_object(Bucket="example-bucket", Key=f"cad/v0/assembly/{sha[:7]}/clip.3mf")
    assert legacy["Body"].read() == BINARY
    meta = client.get_object(Bucket="example-bucket", Key=f"cad/v0/assembly/{sha}/commit_meta.json")
    parsed = json.loads(meta["Body"].read())
    assert "pull_request" not in parsed
    assert "branches" not in parsed
    assert parsed["files_prefix"] == f"cad/v0/assembly/{sha[:7]}"
    assert len(parsed["sha"]) == 40


def test_manifest_json_and_history_index(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip\n\nsecond line", AUTHOR_DATE, COMMIT_DATE)
    export = tmp_path / "export"
    code = main(
        [
            "snapshot",
            sha,
            "--repo",
            str(repo),
            "--backend",
            "local",
            "--export-dir",
            str(export),
            "--map",
            "assembly=cad/v0/assembly",
            "--track",
            "assembly",
            "--repo-name",
            "example-bucket-hw",
        ]
    )
    assert code == 0
    manifest = json.loads((export / sha / "manifest.json").read_text())
    row = next(item for item in manifest["files"] if item["path"] == "clip.3mf")
    assert row["size"] == len(BINARY)
    assert row["sha256"] == hashlib.sha256(BINARY).hexdigest()
    index = export / "cad" / "history" / "example-bucket-hw" / "index.json"
    body = index.read_bytes()
    sidecar = (export / "cad" / "history" / "example-bucket-hw" / "index.json.sha256").read_text().split()[0]
    assert sidecar == hashlib.sha256(body).hexdigest()
    listed = json.loads(body)
    assert listed["snapshots"][0]["sha"] == sha
    assert listed["snapshots"][0]["subject"] == "add clip"
    commit_record = export / "cad" / "history" / "example-bucket-hw" / "commits" / sha / "assembly.json"
    first = commit_record.read_bytes()
    again = main(
        [
            "snapshot",
            "--repo",
            str(repo),
            "--commit",
            sha,
            "--backend",
            "local",
            "--export-dir",
            str(export),
            "--map",
            "assembly=cad/v0/assembly",
            "--track",
            "assembly",
            "--repo-name",
            "example-bucket-hw",
        ]
    )
    assert again == 0
    assert commit_record.read_bytes() == first


def test_resnapshot_after_a_new_branch_and_backfill_stays_idempotent(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path / "hw")
    sha = _commit(repo, "clip.3mf", BINARY, "add clip", AUTHOR_DATE, COMMIT_DATE)
    root = tmp_path / "store"
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(root))
    monkeypatch.chdir(repo)
    base = [
        "snapshot",
        "--repo",
        str(repo),
        "--backend",
        "local",
        "--repo-name",
        "hw",
        "--map",
        "assembly=cad/v0/assembly",
        "--map",
        "plates=cad/v0/plates",
    ]
    assert main([*base, "--commit", sha]) == 0
    meta = root / "cad" / "v0" / "assembly" / sha / "commit_meta.json"
    original = meta.read_bytes()
    assert b"branches" not in original
    _git(repo, "branch", "experiment")
    assert main([*base, "--commit", sha, "--pr", "15"]) == 0
    assert meta.read_bytes() == original
    refs = json.loads((root / "cad" / "history" / "hw" / "refs.json").read_text())
    assert refs["commits"][sha]["branches"] == ["experiment", "main"]
    assert refs["commits"][sha]["pull_request"] == 15
    assert main([*base, "--backfill"]) == 0
    capsys.readouterr()
    assert meta.read_bytes() == original
    assembly = root / "cad" / "history" / "hw" / "commits" / sha / "assembly.json"
    plates = root / "cad" / "history" / "hw" / "commits" / sha / "plates.json"
    assert json.loads(assembly.read_text())["track"] == "assembly"
    assert json.loads(plates.read_text())["track"] == "plates"
    listed = json.loads((root / "cad" / "history" / "hw" / "index.json").read_text())
    assert {(row["sha"], row["track"]) for row in listed["snapshots"]} == {(sha, "assembly"), (sha, "plates")}


def test_multipart_threshold_rejects_parts_under_5_mib(monkeypatch):
    from materialize.snapshot.backend import _multipart_threshold

    monkeypatch.setenv("MATERIALIZE_MULTIPART_THRESHOLD", "8")
    with pytest.raises(CommandError, match="5 MiB"):
        _multipart_threshold()


def test_r2_bucket_uses_the_toml_when_env_is_unset(tmp_path, monkeypatch):
    from materialize.snapshot.backend import r2_bucket

    (tmp_path / "materialize.toml").write_text(
        '[storage]\nbackend = "r2"\nbucket = "from-toml"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert r2_bucket() == "from-toml"
    monkeypatch.setenv("R2_BUCKET", "from-env")
    assert r2_bucket() == "from-env"


def test_multipart_upload_uses_parts(monkeypatch):
    from materialize.snapshot.backend import R2Export

    part = 5 * 1024 * 1024
    monkeypatch.setenv("MATERIALIZE_MULTIPART_THRESHOLD", str(part))
    calls = {"parts": []}

    class Client:
        def create_multipart_upload(self, **kwargs):
            calls["key"] = kwargs["Key"]
            calls["meta"] = kwargs["Metadata"]
            return {"UploadId": "u1"}

        def upload_part(self, **kwargs):
            calls["parts"].append(kwargs["Body"])
            return {"ETag": f"etag-{kwargs['PartNumber']}"}

        def complete_multipart_upload(self, **kwargs):
            calls["complete"] = kwargs["MultipartUpload"]["Parts"]

        def abort_multipart_upload(self, **_kwargs):
            raise AssertionError("abort")

    data = b"a" * part + b"tail"
    R2Export(Client(), "bucket", "snapshots").put("a" * 40, "clip.3mf", data)
    assert calls["parts"] == [b"a" * part, b"tail"]
    assert calls["complete"][0]["PartNumber"] == 1
    assert calls["meta"]["sha256"] == hashlib.sha256(data).hexdigest()


def test_invalid_repo_name_is_rejected_before_upload(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path / "hw")
    sha = _commit(repo, "part.py", b"part = 1\n", "add part", AUTHOR_DATE, COMMIT_DATE)
    store = tmp_path / "store"
    (repo / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "local"',
                f'root = "{store}"',
                'repo = ".."',
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    assert main(["snapshot", "--repo", str(repo), "--commit", sha]) == 1
    assert "invalid repo" in json.loads(capsys.readouterr().out)["error"]
    assert not store.exists()


def test_snapshot_uses_the_repo_config_not_the_cwd(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path / "hw")
    sha = _commit(repo, "part.py", b"part = 1\n", "add part", AUTHOR_DATE, COMMIT_DATE)
    store = tmp_path / "from-repo"
    (repo / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "local"',
                f'root = "{store}"',
                'repo = "example-bucket-hw"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "local"',
                f'root = "{tmp_path / "from-cwd"}"',
                'repo = "wrong-name"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(elsewhere)
    assert main(["snapshot", "--repo", str(repo), "--commit", sha]) == 0
    capsys.readouterr()
    index = store / "cad" / "history" / "example-bucket-hw" / "index.json"
    assert index.is_file()
    assert sha in index.read_text(encoding="utf-8")
    assert not (tmp_path / "from-cwd").exists()
    assert not (store / "cad" / "history" / "hw").exists()
    assert not (store / "cad" / "history" / "wrong-name").exists()


def test_snapshot_round_trip_through_the_local_store(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path / "hw")
    _commit(repo, "projects/part.py", b"part = 1\n", "add part", AUTHOR_DATE, COMMIT_DATE)
    _commit(repo, "plan/layout.json", b"{}", "add plan", AUTHOR_DATE, COMMIT_DATE)
    sha = _commit(repo, "README.md", b"excluded", "add docs", AUTHOR_DATE, COMMIT_DATE)
    root = tmp_path / "store"
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(root))
    monkeypatch.chdir(repo)
    assert main(["snapshot", "--repo", str(repo), "--commit", sha]) == 0
    capsys.readouterr()
    assert main(["ls"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["snapshots"][0]["sha"] == sha
    assert main(["pull", "--snapshot", sha, "--out", str(tmp_path / "restored")]) == 0
    assert listed["snapshots"][0]["prefix"] == f"history/hw/snapshots/{sha}"
    assert (tmp_path / "restored" / "projects/part.py").read_bytes() == b"part = 1\n"
    assert (tmp_path / "restored" / "plan/layout.json").read_bytes() == b"{}"
    assert json.loads(capsys.readouterr().out)["not_uploaded"] == ["README.md"]
    assert not (root / f"history/hw/snapshots/{sha}/README.md").exists()
    assert (tmp_path / "restored" / "manifest.json").is_file()


def test_snapshot_include_config_and_cli_override(tmp_path, capsys):
    repo = _init_repo(tmp_path / "hw")
    _commit(repo, "projects/part.py", b"part", "part", AUTHOR_DATE, COMMIT_DATE)
    _commit(repo, "docs/guide.md", b"guide", "guide", AUTHOR_DATE, COMMIT_DATE)
    sha = _commit(repo, "docs_old/readme.md", b"old", "old", AUTHOR_DATE, COMMIT_DATE)
    config = tmp_path / "snapshot.json"
    config.write_text(json.dumps({"include": ["docs/"]}))
    common = ["snapshot", "--repo", str(repo), "--backend", "local", "--config", str(config)]
    export = tmp_path / "selected"
    assert main([*common, "--export-dir", str(export)]) == 0
    assert not (export / sha / "docs_old/readme.md").exists()
    assert not (export / sha / "projects/part.py").exists()
    assert (export / sha / "docs/guide.md").read_bytes() == b"guide"
    assert main([*common, "--export-dir", str(export)]) == 0
    results = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert results["commits"][0]["action"] == "skipped"

    everything = tmp_path / "everything"
    assert main([*common, "--include", ".", "--export-dir", str(everything)]) == 0
    assert (everything / sha / "docs/guide.md").read_bytes() == b"guide"
    assert (everything / sha / "docs_old/readme.md").read_bytes() == b"old"
    assert (everything / sha / "projects/part.py").read_bytes() == b"part"


def test_default_snapshot_keeps_existing_history_record(tmp_path, monkeypatch, capsys):
    repo = _init_repo(tmp_path / "hw")
    sha = _commit(repo, "projects/part.py", b"part", "part", AUTHOR_DATE, COMMIT_DATE)
    root = tmp_path / "store"
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(root))
    args = ["snapshot", "--repo", str(repo)]
    assert main([*args, "--prefix", "snapshots", "--include", "."]) == 0
    index = root / "cad/history/hw/index.json"
    existing = index.read_bytes()
    assert main(args) == 0
    assert (root / f"history/hw/snapshots/{sha}/projects/part.py").is_file()
    assert index.read_bytes() == existing
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["history"]["updated"] is False


@pytest.fixture
def snapshot_project(tmp_path, monkeypatch):
    from materialize.snapshot import gitio

    _r2_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gitio, "toplevel", lambda path: tmp_path)
    monkeypatch.setattr(gitio, "resolve_commit", lambda repo, rev: "a" * 40)
    monkeypatch.setattr(gitio, "tracked_files", lambda repo, sha: [])
    fields = {
        "sha": "a" * 40, "parents": [], "message": "test", "author_name": "Test",
        "author_email": "test@example.com", "author_date": AUTHOR_DATE, "commit_date": COMMIT_DATE,
        "diff": {"files_changed": 0, "insertions": 0, "deletions": 0, "name_status": []},
    }
    monkeypatch.setattr(gitio, "commit_fields", lambda repo, sha: fields)

    def unexpected_client(*args, **kwargs):
        pytest.fail("unexpected remote client")

    monkeypatch.setattr("materialize.snapshot.command.r2_client", unexpected_client)
    monkeypatch.setattr("materialize.storage.build_s3_client", unexpected_client)
    return tmp_path / "materialize.toml"


@pytest.mark.parametrize("history", [None, '[storage.history]\nbucket = "history-only"\n'])
@pytest.mark.parametrize("backend", [None, "r2"])
def test_snapshot_requires_remote_opt_in(snapshot_project, monkeypatch, capsys, history, backend):
    monkeypatch.setenv("R2_ENDPOINT_URL", "http://127.0.0.1:9")
    if backend:
        monkeypatch.setenv("MATERIALIZE_STORAGE", backend)
    if history:
        snapshot_project.write_text(history)
    assert main(["snapshot"]) == 1
    assert "--export-dir" in json.loads(capsys.readouterr().out)["error"]


def test_snapshot_export_overrides_remote_hook(snapshot_project):
    Path("hook.json").write_text('{"backend":"r2"}')
    assert main(["snapshot", "--config", "hook.json", "--export-dir", "export"]) == 0
    assert (Path("export") / ("a" * 40) / "manifest.json").is_file()


def test_snapshot_commit_record_is_immutable():
    from materialize.snapshot.history import update_index

    objects = {}
    key = f"history/repo/commits/{'a' * 40}/default.json"

    def write(name, data, *, immutable=False):
        assert immutable == (name == key)
        objects[name] = data

    record = {"sha": "a" * 40, "track": "default", "prefix": "snapshots"}
    update_index(objects.get, write, "history", "repo", [record])
    original = objects[key]
    with pytest.raises(CommandError, match="different bytes"):
        update_index(objects.get, write, "history", "repo", [dict(record, subject="changed")])
    assert objects[key] == original


@pytest.mark.parametrize("export", [False, True])
def test_snapshot_local_wins_over_r2_env(snapshot_project, export, capsys):
    args = ["snapshot"]
    if export:
        args.extend(["--export-dir", "export"])
        root = Path("export")
        folder = root
    else:
        snapshot_project.write_text('[storage.history]\nbackend = "local"\nroot = "local"\n')
        root = Path("local")
        folder = root / "history" / snapshot_project.parent.name / "snapshots"
    assert main(args) == 0
    output = capsys.readouterr()
    assert str(root.resolve()) in output.err
    assert "test-secret" not in output.err + output.out
    assert (folder / ("a" * 40) / "manifest.json").is_file()
    assert (root / "cad/history" / snapshot_project.parent.name / "index.json").is_file()


def test_snapshot_disabled_or_conflicting_history(snapshot_project, capsys):
    snapshot_project.write_text('[storage.history]\nenabled = false\n')
    assert main(["snapshot", "--if-enabled", "--backend", "r2"]) == 0
    assert not capsys.readouterr().out
    assert main(["snapshot", "--export-dir", "export"]) == 1
    assert not Path("export").exists()
    snapshot_project.write_text('[storage]\nbackend = "local"\n')
    Path("hook.json").write_text('{"backend":"r2"}')
    assert main(["snapshot", "--config", "hook.json"]) == 1
    assert main(["snapshot", "--backend", "r2", "--export-dir", "export"]) == 1


def test_snapshot_explicit_remote_overrides_local_history(snapshot_project, monkeypatch):
    snapshot_project.write_text('[storage]\nbackend = "local"\n')
    client = FakeS3()
    monkeypatch.setattr("materialize.snapshot.command.r2_client", lambda: client)
    assert main(["snapshot", "--backend", "r2"]) == 0
    assert {bucket for bucket, key in client.writes} == {os.environ["R2_BUCKET"]}
    assert not Path("data/store").exists()


@pytest.mark.parametrize("explicit", [True, False])
def test_snapshot_history_bucket_for_objects_and_index(snapshot_project, monkeypatch, capsys, explicit):
    args = ["snapshot", "--backend", "r2"] if explicit else ["snapshot"]
    backend = "" if explicit else 'backend = "r2"\n'
    snapshot_project.write_text(f'[storage.history]\n{backend}bucket = "history-only"\n')
    client = FakeS3()
    calls = []
    monkeypatch.setattr("materialize.storage.build_s3_client", lambda settings: calls.append(settings) or client)
    assert main(args) == 0
    output = capsys.readouterr()
    assert "s3://history-only" in output.err
    assert "test-key" not in output.err + output.out
    assert "test-secret" not in output.err + output.out
    assert len(calls) == 1
    assert calls[0].endpoint == "https://abc123.r2.cloudflarestorage.com"
    assert {bucket for bucket, key in client.writes} == {"history-only"}
    assert any(key.endswith("/manifest.json") for bucket, key in client.writes)
    assert any(key.endswith("/index.json") for bucket, key in client.writes)
    assert main([*args, "--pr", "12"]) == 0
    assert client.writes[-1][1].endswith("/refs.json")


@pytest.mark.parametrize("identical", [True, False])
def test_local_snapshot_competing_writer(tmp_path, monkeypatch, identical):
    backend = LocalExport(tmp_path)
    sha = "a" * 40
    winner = b"first"
    link = os.link

    def compete(source, target):
        monkeypatch.setattr(os, "link", link)
        backend.put(sha, "part", winner)
        link(source, target)

    monkeypatch.setattr(os, "link", compete)
    if identical:
        backend.put(sha, "part", winner)
    else:
        with pytest.raises(CommandError, match="different bytes"):
            backend.put(sha, "part", b"other")
    assert backend.get(sha, "part") == winner
    assert backend.list_rel(sha) == {"part": len(winner)}


def test_r2_snapshot_propagates_non_conflict(monkeypatch):
    from botocore.exceptions import ClientError

    client = FakeS3()
    error = ClientError(
        {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
        "PutObject",
    )

    def deny(**kwargs):
        raise error

    monkeypatch.setattr(client, "put_object", deny)
    with pytest.raises(ClientError) as caught:
        R2Export(client, "example-bucket", "snapshots").put("a" * 40, "part", b"data")
    assert caught.value is error
    assert not client.reads


@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize("identical", [True, False])
def test_r2_snapshot_competing_writer(monkeypatch, multipart, identical):
    part = 5 * 1024 * 1024
    monkeypatch.setenv("MATERIALIZE_MULTIPART_THRESHOLD", str(part))
    data = b"a" * (part + 1 if multipart else 1)
    winner = data if identical else b"b" * len(data)

    class Race(FakeS3):
        def create_multipart_upload(self, *, Metadata, **kwargs):
            return super().create_multipart_upload(**kwargs)

        def abort_multipart_upload(self, *, UploadId, **kwargs):
            del self.uploads[UploadId]

        def put_object(self, *, Bucket, Key, **kwargs):
            # The other writer wins just before PUT or multipart completion.
            super().put_object(Bucket=Bucket, Key=Key, Body=winner)
            return super().put_object(Bucket=Bucket, Key=Key, **kwargs)

    client = Race()
    backend = R2Export(client, "bucket", "snapshots")
    sha = "a" * 40
    if identical:
        backend.put(sha, "part", data)
    else:
        with pytest.raises(CommandError, match="identical bytes"):
            backend.put(sha, "part", data)
    target = ("bucket", backend.key(sha, "part"))
    assert client.objects[target] == winner
    assert client.reads == client.writes == [target]
    assert not client.uploads
