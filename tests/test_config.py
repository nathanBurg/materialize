"""Storage config file, env overrides, and doctor checks."""

import json
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from materialize.cli import main
from materialize.config import configure_storage, load_storage_settings, r2_endpoint
from materialize.doctor import sigv4_parts
from materialize.errors import CommandError
from materialize.storage import LocalStore, storage_from_env


class _Body:
    def __init__(self, data: bytes):
        self._data = data

    def read(self) -> bytes:
        return self._data


class FakeS3:
    def __init__(self, *, sigv4: bool = True, body: bytes | None = None):
        self.objects = {}
        self.sigv4 = sigv4
        self.body = body

    def head_bucket(self, **_kwargs):
        return {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None):
        if IfNoneMatch == "*" and (Bucket, Key) in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[(Bucket, Key)] = Body

    def list_objects_v2(self, *, Bucket, Prefix, ContinuationToken=None):
        contents = [
            {"Key": key, "Size": len(data)}
            for (bucket, key), data in self.objects.items()
            if bucket == Bucket and key.startswith(Prefix)
        ]
        return {"Contents": contents, "IsTruncated": False}

    def get_object(self, *, Bucket, Key):
        data = self.body if self.body is not None else self.objects[(Bucket, Key)]
        return {"Body": _Body(data)}

    def delete_object(self, *, Bucket, Key):
        self.objects.pop((Bucket, Key), None)

    def generate_presigned_url(self, **_kwargs):
        if not self.sigv4:
            return "https://example.invalid/probe?AWSAccessKeyId=AKIATEST&Signature=abc&Expires=60"
        return (
            "https://example.invalid/probe?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=test%2F20261123%2Fauto%2Fs3%2Faws4_request"
            "&X-Amz-Signature=deadbeef"
        )


def test_r2_preset_writes_endpoint_and_preserves_trajectory(tmp_path, monkeypatch, capsys):
    path = tmp_path / "materialize.toml"
    path.write_text('[trajectory]\nbucket = "example-bucket"\nproject = "example-bucket"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert (
        main(
            [
                "config",
                "storage",
                "--backend",
                "r2",
                "--bucket",
                "widgets",
                "--account-id",
                "abc123",
                "--non-interactive",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["endpoint"] == "https://abc123.r2.cloudflarestorage.com"
    text = path.read_text(encoding="utf-8")
    assert "abc123.r2.cloudflarestorage.com" in text
    assert "ACCESS_KEY" not in text
    assert "SECRET" not in text
    import tomllib

    document = tomllib.loads(text)
    assert document["trajectory"]["project"] == "example-bucket"
    assert document["storage"]["backend"] == "r2"
    assert document["storage"]["prefixes"]["history"] == "cad/history"
    example = (tmp_path / ".env.example").read_text(encoding="utf-8")
    assert "R2_SECRET_ACCESS_KEY=" in example
    assert "do not put" in example.lower() or "Do not put" in example


def test_config_prompts_for_people_and_flags_for_agents(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(CommandError, match="bucket is required"):
        configure_storage(_args(backend="s3", non_interactive=True))
    monkeypatch.setattr("materialize.config._prompts_allowed", lambda _flag: True)
    answers = iter(["r2", "widgets", "acct"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    result = configure_storage(_args())
    assert result["endpoint"] == r2_endpoint("acct")
    assert "SECRET" not in Path(result["path"]).read_text(encoding="utf-8")


def test_env_and_dotenv_override_the_file(tmp_path, monkeypatch):
    (tmp_path / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "s3"',
                'bucket = "from-file"',
                'endpoint = "http://file.example"',
                'region = "from-file"',
                'root = "file-root"',
                "",
                "[storage.prefixes]",
                'parts = "file-parts"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "S3_ACCESS_KEY_ID=from-dotenv\nS3_SECRET_ACCESS_KEY=dotenv-secret\n",
        encoding="utf-8",
    )
    settings = load_storage_settings(tmp_path)
    assert settings.backend == "s3"
    assert settings.bucket == "from-file"
    assert settings.access_key == "from-dotenv"
    assert settings.prefixes["parts"] == "file-parts"
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(tmp_path / "env-root"))
    monkeypatch.setenv("S3_BUCKET", "from-env")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "from-env-key")
    monkeypatch.setenv("MATERIALIZE_PARTS_PREFIX", "env-parts")
    settings = load_storage_settings(tmp_path)
    assert settings.backend == "local"
    assert settings.root == str(tmp_path / "env-root")
    assert settings.bucket == "from-env"
    assert settings.access_key == "from-env-key"
    assert settings.prefixes["parts"] == "env-parts"
    store = storage_from_env(tmp_path)
    assert isinstance(store, LocalStore)
    assert store.root == Path(settings.root)


def test_r2_env_overrides_toml_for_every_s3_setting(tmp_path, monkeypatch):
    (tmp_path / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "r2"',
                'bucket = "from-file"',
                'endpoint = "https://file.example"',
                'account_id = "fileacct"',
                'region = "from-file"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "R2_BUCKET=from-dotenv",
                "R2_ENDPOINT_URL=https://dotenv.example",
                "R2_REGION=dotenv-region",
                "R2_ACCOUNT_ID=dotenvacct",
                "S3_ACCESS_KEY_ID=dotenv-s3-key",
                "S3_SECRET_ACCESS_KEY=dotenv-s3-secret",
                "",
            ]
        ),
        encoding="utf-8",
    )
    settings = load_storage_settings(tmp_path)
    assert settings.bucket == "from-dotenv"
    assert settings.endpoint == "https://dotenv.example"
    assert settings.region == "dotenv-region"
    assert settings.account_id == "dotenvacct"
    assert settings.access_key == "dotenv-s3-key"
    monkeypatch.setenv("R2_BUCKET", "from-r2-env")
    monkeypatch.setenv("R2_ENDPOINT_URL", "http://r2user:r2secret@env.example")
    monkeypatch.setenv("R2_REGION", "env-region")
    monkeypatch.setenv("R2_ACCOUNT_ID", "envacct")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "r2-env-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-env-secret")
    settings = load_storage_settings(tmp_path)
    assert settings.bucket == "from-r2-env"
    assert settings.endpoint == "http://r2user:r2secret@env.example"
    assert settings.region == "env-region"
    assert settings.account_id == "envacct"
    assert settings.access_key == "r2-env-key"
    assert settings.secret_key == "r2-env-secret"
    assert settings.public()["endpoint"] == "http://[REDACTED]@env.example"
    assert "r2secret" not in json.dumps(settings.public())
    monkeypatch.setenv("S3_BUCKET", "from-s3-env")
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://s3.example")
    monkeypatch.setenv("S3_REGION", "s3-region")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "s3-env-key")
    settings = load_storage_settings(tmp_path)
    assert settings.bucket == "from-s3-env"
    assert settings.endpoint == "https://s3.example"
    assert settings.region == "s3-region"
    assert settings.access_key == "s3-env-key"


def test_r2_account_id_does_not_replace_a_file_endpoint(tmp_path, monkeypatch):
    (tmp_path / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "r2"',
                'bucket = "from-file"',
                'endpoint = "https://file.example"',
                'account_id = "fileacct"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("R2_ACCOUNT_ID", "envacct")
    settings = load_storage_settings(tmp_path)
    assert settings.account_id == "envacct"
    assert settings.endpoint == "https://file.example"
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://s3.example")
    settings = load_storage_settings(tmp_path)
    assert settings.endpoint == "https://s3.example"
    monkeypatch.delenv("S3_ENDPOINT_URL")
    (tmp_path / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "r2"',
                'bucket = "from-file"',
                'account_id = "fileacct"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    settings = load_storage_settings(tmp_path)
    assert settings.endpoint == "https://envacct.r2.cloudflarestorage.com"


def test_redaction_stays_inside_one_url():
    from materialize.config import redact_credentials

    untouched = '{"endpoint":"https://file.example","note":"owner@example.com"}'
    assert redact_credentials(untouched) == untouched
    secret = '{"endpoint":"http://user:s3cret@127.0.0.1:9000","note":"owner@example.com"}'
    cleaned = redact_credentials(secret)
    assert json.loads(cleaned)["endpoint"] == "http://[REDACTED]@127.0.0.1:9000"
    assert json.loads(cleaned)["note"] == "owner@example.com"
    assert "s3cret" not in cleaned
    for password in ('pass,word', 'pass"word', "pass'word", "pass\\word", "pass{word}"):
        raw = f"http://user:{password}@127.0.0.1:9"
        assert password not in redact_credentials(raw)
        assert redact_credentials(raw) == "http://[REDACTED]@127.0.0.1:9"
    for password in ("pa#ss", "pa?ss", "pa[ss]", "pa]ss", "pass word"):
        raw = f"http://user:{password}@127.0.0.1:9"
        cleaned = redact_credentials(raw)
        assert password not in cleaned
        assert cleaned == "http://[REDACTED]@127.0.0.1:9"
    pair = "x=https://u:p@h1,https://u2:p2@h2"
    cleaned = redact_credentials(pair)
    assert "u:p@" not in cleaned
    assert "u2:p2" not in cleaned
    assert cleaned == "x=https://[REDACTED]@h1,https://[REDACTED]@h2"
    plain = 'could not reach http://user:pa"ss@127.0.0.1:9/bucket'
    cleaned = redact_credentials(plain)
    assert 'pa"ss' not in cleaned
    assert cleaned == "could not reach http://[REDACTED]@127.0.0.1:9/bucket"
    nested = "https://h/cb?next=https://u:p@h2/"
    assert redact_credentials(nested) == "https://h/cb?next=https://[REDACTED]@h2/"
    spaced = "postgres://u:p@h/db,https://u2:p2@h2/db2"
    assert "u2:p2" not in redact_credentials(spaced)
    assert "u:p@" not in redact_credentials(spaced)
    # A path @ and a later email are not credentials.
    plain_url = "https://r2.example.com/bucket for user bob@example.com"
    assert redact_credentials(plain_url) == plain_url
    pinned = "Pin https://unpkg.com/three@0.160.0/build/three.module.js"
    assert redact_credentials(pinned) == pinned
    with_port = "https://r2.example.com:443/bucket for bob@example.com"
    assert redact_credentials(with_port) == with_port
    assert redact_credentials("https://onlyuser@example.com/bucket") == "https://[REDACTED]@example.com/bucket"
    # A slash or a dotted user stays inside the password until @host.
    # :digits/ is a port, covered by with_port above.
    leaked = (
        "https://AKIAIOSFODNN7EXAMPLE:wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        "@abc.r2.cloudflarestorage.com/bucket"
    )
    assert redact_credentials(leaked) == "https://[REDACTED]@abc.r2.cloudflarestorage.com/bucket"
    assert redact_credentials("ak:se/cret@acct") == "[REDACTED]@acct"
    assert redact_credentials("user:pa/ss@host") == "[REDACTED]@host"
    assert redact_credentials("https://first.last:pa ss@host/x") == "https://[REDACTED]@host/x"


def test_doctor_redacts_credentials_in_every_endpoint(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://user:s3cret@127.0.0.1:9000")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")

    def boom(settings):
        raise CommandError(f"connect failed for {settings.endpoint}")

    monkeypatch.setattr("materialize.storage.build_s3_client", boom)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "s3cret" not in out
    assert "user:s3cret" not in out
    assert "[REDACTED]@" in out
    payload = json.loads(out)
    assert payload["storage"]["endpoint"] == "http://[REDACTED]@127.0.0.1:9000"
    assert "s3cret" not in payload["checks"][1]["error"]


def test_doctor_redacts_a_password_that_urllib_splits(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://user:pa#ss@127.0.0.1:9")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")

    def boom(settings):
        raise CommandError(f"connect failed for {settings.endpoint}")

    monkeypatch.setattr("materialize.storage.build_s3_client", boom)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "pa#ss" not in out
    assert "user:pa" not in out
    payload = json.loads(out)
    assert payload["storage"]["endpoint"] == "http://[REDACTED]@127.0.0.1:9"
    assert "pa#ss" not in payload["checks"][1]["error"]


def test_doctor_reports_when_the_port_is_out_of_range(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://user:secret@127.0.0.1:99999")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")
    code = main(["doctor"])
    out = capsys.readouterr().out
    assert "user:secret" not in out
    assert "Port out of range" not in out
    payload = json.loads(out)
    assert payload["command"] == "doctor"
    assert code == 1


def test_doctor_redacts_a_password_that_contains_a_comma(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://user:pass,word@127.0.0.1:9")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")

    def boom(settings):
        raise CommandError(f"connect failed for {settings.endpoint}")

    monkeypatch.setattr("materialize.storage.build_s3_client", boom)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "pass,word" not in out
    assert "user:pass" not in out
    payload = json.loads(out)
    assert payload["storage"]["endpoint"] == "http://[REDACTED]@127.0.0.1:9"
    assert "pass,word" not in payload["checks"][1]["error"]


def test_publish_runs_and_logs_use_configured_prefixes(tmp_path, monkeypatch):
    import os
    import subprocess

    from materialize import jobs
    from materialize.publish import publish, publish_run
    from materialize.trajectory import _logs_prefix

    repo = tmp_path / "repo"
    repo.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "materialize",
            "GIT_AUTHOR_EMAIL": "materialize@example.com",
            "GIT_COMMITTER_NAME": "materialize",
            "GIT_COMMITTER_EMAIL": "materialize@example.com",
        }
    )
    subprocess.check_call(["git", "init"], cwd=repo, env=env)
    (repo / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "local"',
                f'root = "{tmp_path / "store"}"',
                "",
                "[storage.prefixes]",
                'parts = "cad/parts"',
                'runs = "cad/runs"',
                'logs = "cad/logs"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "a.txt").write_text("a\n")
    subprocess.check_call(["git", "add", "a.txt", "materialize.toml"], cwd=repo, env=env)
    subprocess.check_call(["git", "commit", "-m", "init"], cwd=repo, env=env)
    job = tmp_path / "job"
    jobs.create(job, "cube", "part.py", {})
    jobs.approve(job, "design")
    (job / "model.3mf").write_bytes(b"mesh")
    monkeypatch.chdir(repo)
    sha = "a" * 40
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", sha)
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(tmp_path / "store"))
    store = LocalStore(tmp_path / "store")
    result = publish(job, store, repo=repo)
    assert result["part_prefix"] == f"cad/parts/{sha}/cube"
    assert (tmp_path / "store" / "cad" / "parts" / sha / "cube" / "model.3mf").read_bytes() == b"mesh"
    assert not (tmp_path / "store" / "parts").exists()
    run = tmp_path / "run"
    run.mkdir()
    (run / "outcome.json").write_text("{}\n")
    publish_run(store, "run1", run)
    assert (tmp_path / "store" / "cad" / "runs" / "run1" / "outcome.json").is_file()
    assert not (tmp_path / "store" / "runs").exists()
    assert _logs_prefix() == "cad/logs"


def test_secrets_are_rejected_in_the_config_file(tmp_path):
    path = tmp_path / "materialize.toml"
    path.write_text('[storage]\nbackend = "s3"\naccess_key = "nope"\n', encoding="utf-8")
    with pytest.raises(CommandError, match="secrets"):
        load_storage_settings(tmp_path)
    original = path.read_text(encoding="utf-8")
    path.write_text('[notes]\napi_key = "nope"\n', encoding="utf-8")
    with pytest.raises(CommandError, match="secrets"):
        configure_storage(_args(backend="local", root="data/store", non_interactive=True, file=path))
    assert path.read_text(encoding="utf-8") == '[notes]\napi_key = "nope"\n'


def test_local_doctor_checks_put_get_and_delete(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "store"
    assert (
        main(
            [
                "config",
                "storage",
                "--backend",
                "local",
                "--root",
                str(root),
                "--non-interactive",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["doctor"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    by_name = {item["name"]: item for item in payload["checks"]}
    assert by_name["put"]["ok"] is True
    assert by_name["get"]["ok"] is True
    assert by_name["delete"]["ok"] is True
    assert by_name["sigv4"]["skipped"] is True
    assert list(root.glob("materialize-doctor/**/*")) == []
    assert payload["storage"]["credentials"] == {"access_key": False, "secret_key": False}


def test_doctor_uses_a_fake_s3_client(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")
    fake = FakeS3()
    monkeypatch.setattr("materialize.storage.build_s3_client", lambda _settings: fake)
    assert main(["doctor"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert [item["name"] for item in payload["checks"]] == [
        "credentials",
        "bucket",
        "put",
        "conditional_put",
        "list",
        "get",
        "sigv4",
        "delete",
    ]
    assert payload["checks"][6]["algorithm"] == "AWS4-HMAC-SHA256"
    assert "test-secret" not in json.dumps(payload)
    assert fake.objects == {}


def test_doctor_fails_on_a_bad_read_or_sigv2_url(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setattr("materialize.storage.build_s3_client", lambda _settings: FakeS3(body=b"other"))
    assert main(["doctor"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    get = next(item for item in payload["checks"] if item["name"] == "get")
    assert get["ok"] is False
    monkeypatch.setattr("materialize.storage.build_s3_client", lambda _settings: FakeS3(sigv4=False))
    assert main(["doctor"]) == 1
    payload = json.loads(capsys.readouterr().out)
    sig = next(item for item in payload["checks"] if item["name"] == "sigv4")
    assert sig["ok"] is False
    assert "SigV2" in sig["error"]


def test_doctor_reports_missing_credentials(tmp_path, monkeypatch, capsys):
    _write_s3(tmp_path, backend="r2", account="acct99")
    monkeypatch.chdir(tmp_path)
    assert main(["doctor"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["checks"][0]["name"] == "credentials"
    assert payload["checks"][0]["ok"] is False
    assert payload["storage"]["endpoint"] == "https://acct99.r2.cloudflarestorage.com"
    assert "secret" not in json.dumps(payload["checks"])


def test_sigv4_parser_rejects_unsigned_urls():
    parsed = sigv4_parts(
        "https://bucket.example/key?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=test%2F20261123%2Fauto%2Fs3%2Faws4_request&X-Amz-Signature=abc"
    )
    assert parsed["algorithm"] == "AWS4-HMAC-SHA256"
    with pytest.raises(CommandError, match="SigV2"):
        sigv4_parts("https://bucket.example/key?AWSAccessKeyId=AKIATEST&Signature=abc")
    with pytest.raises(CommandError, match="not SigV4"):
        sigv4_parts("https://bucket.example/key")


def test_doctor_moto_round_trip(tmp_path, monkeypatch, capsys):
    pytest.importorskip("moto")
    from moto import mock_aws

    _write_s3(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    with mock_aws():
        import boto3

        boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test-key",
            aws_secret_access_key="test-secret",
        ).create_bucket(Bucket="widgets")
        code = main(["doctor"])
        payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    assert payload["checks"][-2]["algorithm"] == "AWS4-HMAC-SHA256"
    assert payload["checks"][-1] == {"name": "delete", "ok": True}


def test_local_store_delete_removes_the_key_and_keeps_the_blob(tmp_path):
    store = LocalStore(tmp_path)
    digest = store.put("parts/clip/model.stl", b"same-bytes")
    store.delete("parts/clip/model.stl")
    assert store.read("parts/clip/model.stl") is None
    assert (tmp_path / "blobs" / digest[:2] / digest).read_bytes() == b"same-bytes"


def _write_s3(tmp_path: Path, backend: str = "s3", account: str = "") -> None:
    lines = [
        "[storage]",
        f'backend = "{backend}"',
        'bucket = "widgets"',
        'region = "us-east-1"',
    ]
    if account:
        lines.append(f'account_id = "{account}"')
    (tmp_path / "materialize.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


class _args:
    def __init__(self, **kwargs):
        self.backend = kwargs.get("backend")
        self.bucket = kwargs.get("bucket")
        self.account_id = kwargs.get("account_id")
        self.endpoint = kwargs.get("endpoint")
        self.region = kwargs.get("region")
        self.root = kwargs.get("root")
        self.file = kwargs.get("file")
        self.non_interactive = kwargs.get("non_interactive", False)
        self.parts_prefix = None
        self.runs_prefix = None
        self.snapshots_prefix = None
        self.history_prefix = None
        self.logs_prefix = None
