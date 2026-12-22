"""Trajectory records, redaction, opt-out, and R2 upload."""

import hashlib
import json
import os
import re
import subprocess
import uuid
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from materialize.cli import main
from materialize.trajectory import (
    classify_stdout,
    git_context,
    logging_enabled,
    r2_client_from_env,
    redact_argv,
    redact_text,
    resolve_bucket,
    slug_from_remote,
    upload_bytes,
    upload_session,
)

ROOT = Path(__file__).resolve().parents[1]
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$")
GITHUB = "ghp_" + ("a" * 36)
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
SECRET_VALUE = "super-secret-value-not-for-logs"

COMMAND_FIELDS = {
    "type",
    "session_id",
    "prompt_id",
    "ts",
    "project",
    "repo",
    "branch",
    "head_sha",
    "cmd",
    "cwd",
    "env_keys_set",
    "stderr_tail",
    "exit_code",
    "duration_ms",
    "job_id",
    "job_path",
    "job_status_before",
    "job_status_after",
    "files_written",
}


def _enable(monkeypatch, directory: Path, session: str | None = None) -> None:
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "1")
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_DIR", str(directory))
    if session:
        monkeypatch.setenv("MATERIALIZE_SESSION_ID", session)


def _job(path: Path, status: str = "draft", name: str = "clip") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "job.json").write_text(
        json.dumps(
            {
                "name": name,
                "status": status,
                "module": "part.py",
                "params": {},
                "slice": None,
            }
        )
        + "\n"
    )
    return path


def _read(directory: Path, session: str) -> list[dict]:
    path = directory / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _commands(records: list[dict]) -> list[dict]:
    return [record for record in records if record["type"] == "command"]


@pytest.mark.parametrize(
    "raw, secret",
    [
        (f"key {AWS_KEY} end", AWS_KEY),
        ("key ASIAIOSFODNN7EXAMPLE end", "ASIAIOSFODNN7EXAMPLE"),
        (f"clone {GITHUB}", GITHUB),
        ("oauth gho_" + ("b" * 20), "gho_" + ("b" * 20)),
        ("pat github_pat_" + ("c" * 22), "github_pat_" + ("c" * 22)),
        ("Authorization: Bearer supersecretvalue1", "supersecretvalue1"),
        ("model sk-" + ("d" * 20), "sk-" + ("d" * 20)),
        ("api_key=topsecretvalue", "topsecretvalue"),
        ("R2_SECRET_ACCESS_KEY=abcdef123456", "abcdef123456"),
        ("R2_ACCESS_KEY_ID=0123456789abcdef", "0123456789abcdef"),
        ("password: hunter2", "hunter2"),
        ('{"token": "abc123"}', "abc123"),
        ("https://x-access-token:s3cret@github.com/nathanBurg/materialize", "s3cret"),
        (
            "-----BEGIN PRIVATE KEY-----\nSECRETDATA\n-----END PRIVATE KEY-----",
            "SECRETDATA",
        ),
    ],
)
def test_redact_patterns(raw, secret):
    scrubbed = redact_text(raw)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_redact_leaves_ordinary_text():
    text = "tokenizer=wordpiece length=18 head_sha=0123456789abcdef0123456789abcdef01234567"
    assert redact_text(text) == text


def test_redact_argv_flags():
    argv = [
        "approve",
        "--token",
        "sekret",
        "jobs/clip",
        "--password=hunter2",
        "--out=jobs/" + GITHUB,
    ]
    redacted = redact_argv(argv)
    assert redacted[:4] == ["approve", "--token", "[REDACTED]", "jobs/clip"]
    assert redacted[4] == "--password=[REDACTED]"
    assert GITHUB not in redacted[5]
    assert redacted[5].startswith("--out=")
    plain = ["build", "examples/stage_clip/part.py", "--out", "jobs/clip"]
    assert redact_argv(plain) == plain


def test_slug_drops_userinfo():
    https = slug_from_remote(
        "https://x-access-token:s3cret@github.com/nathanBurg/materialize.git"
    )
    ssh = slug_from_remote("git@github.com:nathanBurg/materialize.git")
    assert https == "nathanBurg/materialize"
    assert ssh == "nathanBurg/materialize"
    assert "s3cret" not in https


def test_git_context_has_full_sha_and_no_remote_secret():
    url = subprocess.check_output(
        ["git", "config", "--get", "remote.origin.url"],
        cwd=ROOT,
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()
    expected = slug_from_remote(url)
    ctx = git_context(ROOT)
    assert ctx["repo"] == expected
    assert SHA_RE.fullmatch(ctx["head_sha"])
    assert ctx["branch"]
    assert "@" not in ctx["repo"]
    assert "x-access-token" not in json.dumps(ctx)


def test_default_logging_is_on_and_zero_opts_out(monkeypatch):
    monkeypatch.delenv("MATERIALIZE_TRAJECTORY_LOG", raising=False)
    assert logging_enabled() is True
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "0")
    assert logging_enabled() is False
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "1")
    assert logging_enabled() is True


def test_command_record_schema(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-schema"
    _enable(monkeypatch, logs, session)
    job = _job(tmp_path / "clip")
    assert main(["approve", str(job), "design"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["status"] == "design_approved"
    records = _read(logs, session)
    assert len(records) == 1
    record = records[0]
    assert COMMAND_FIELDS <= set(record)
    assert "stdout_tail" not in record
    assert record["type"] == "command"
    assert record["session_id"] == session
    assert record["prompt_id"] is None
    assert TS_RE.fullmatch(record["ts"])
    assert SHA_RE.fullmatch(record["head_sha"])
    assert record["cmd"] == ["approve", str(job), "design"]
    assert record["cwd"] == os.getcwd()
    assert record["stdout_json"]["command"] == "approve"
    assert record["stdout_json"]["status"] == "design_approved"
    assert record["stderr_tail"] == ""
    assert record["exit_code"] == 0
    assert isinstance(record["duration_ms"], int) and record["duration_ms"] >= 0
    assert record["job_id"] == "clip"
    assert record["job_status_before"] == "draft"
    assert record["job_status_after"] == "design_approved"
    assert "MATERIALIZE_TRAJECTORY_LOG" in record["env_keys_set"]
    assert record["env_keys_set"] == sorted(record["env_keys_set"])
    assert all(isinstance(name, str) for name in record["env_keys_set"])


def test_invocation_redacts_stdout_and_argv(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-redact"
    _enable(monkeypatch, logs, session)
    secret_path = tmp_path / GITHUB
    assert main(["approve", str(secret_path), "design"]) == 1
    captured = capsys.readouterr()
    # The command's own stdout is left as the tool printed it.
    assert GITHUB in captured.out
    assert "Traceback" not in captured.err
    text = (logs / f"{session}.jsonl").read_text(encoding="utf-8")
    assert GITHUB not in text
    assert "[REDACTED]" in text
    record = _read(logs, session)[0]
    assert record["exit_code"] == 1
    assert all(GITHUB not in arg for arg in record["cmd"])
    assert GITHUB not in json.dumps(record["stdout_json"])


def test_opt_out_skips_the_log_and_keeps_output(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "0")
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_DIR", str(logs))
    job = _job(tmp_path / "clip")
    assert main(["approve", str(job), "design"]) == 0
    first = capsys.readouterr().out
    assert not logs.exists()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("hello\n")
    assert main(["log", "start", "--prompt-file", str(prompt)]) == 0
    skipped = json.loads(capsys.readouterr().out)
    assert skipped["ok"] is True
    assert skipped["logged"] is False
    assert skipped["reason"] == "MATERIALIZE_TRAJECTORY_LOG=0"
    assert not logs.exists()
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "1")
    _job(tmp_path / "clip")
    assert main(["approve", str(job), "design"]) == 0
    second = capsys.readouterr().out
    assert first == second


def test_files_written_sha256(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    session = "sess-files"
    _enable(monkeypatch, logs, session)
    job = _job(tmp_path / "clip")
    assert main(["approve", str(job), "design"]) == 0
    record = _read(logs, session)[0]
    written = record["files_written"]
    match = [item for item in written if item["path"].endswith("job.json")]
    assert len(match) == 1
    data = (job / "job.json").read_bytes()
    assert match[0]["size"] == len(data)
    assert match[0]["sha256"] == hashlib.sha256(data).hexdigest()
    assert set(match[0]) == {"path", "size", "sha256"}


def test_header_and_final_records(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-header"
    _enable(monkeypatch, logs, session)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Design a clip.\nAuthorization: Bearer supersecretvalue1\n")
    assert main(["log", "start", "--prompt-file", str(prompt), "--agent", "cursor", "--model", "grok-small"]) == 0
    captured = capsys.readouterr()
    started = json.loads(captured.out)
    assert started["logged"] is True
    assert started["record"] == "session_start"
    assert "supersecretvalue1" not in captured.out
    assert main(["log", "end", "--outcome", "success", "--qa-verdict", "pass"]) == 0
    ended = json.loads(capsys.readouterr().out)
    assert ended["ok"] is True
    assert ended["outcome"] == "success"
    assert ended["qa_verdict"] == "pass"
    records = _read(logs, session)
    kinds = [record["type"] for record in records]
    assert kinds == ["session_start", "command", "session_end", "command"]
    header = records[0]
    assert header["prompt"].startswith("Design a clip.")
    assert "supersecretvalue1" not in header["prompt"]
    assert "Bearer [REDACTED]" in header["prompt"]
    assert header["agent"] == "cursor"
    assert header["model"] == "grok-small"
    assert header["host"]
    assert header["session_id"] == session
    assert uuid.UUID(header["prompt_id"]).version == 4
    assert TS_RE.fullmatch(header["ts"])
    final = records[2]
    assert final["type"] == "session_end"
    assert final["outcome"] == "success"
    assert final["qa_verdict"] == "pass"
    assert final["prompt_id"] == header["prompt_id"]
    assert TS_RE.fullmatch(final["ts"])
    assert _commands(records)[0]["prompt_id"] == header["prompt_id"]
    assert _commands(records)[1]["cmd"][:2] == ["log", "end"]
    text = (logs / f"{session}.jsonl").read_text(encoding="utf-8")
    assert "supersecretvalue1" not in text


def test_auto_header_from_env_is_written_once(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    session = "sess-auto"
    _enable(monkeypatch, logs, session)
    monkeypatch.setenv("MATERIALIZE_AGENT_PROMPT", "Make a clip. api_key=topsecretvalue")
    monkeypatch.setenv("MATERIALIZE_AGENT_NAME", "cloud-agent")
    monkeypatch.setenv("MATERIALIZE_AGENT_MODEL", "grok-small")
    job = _job(tmp_path / "clip")
    assert main(["approve", str(job), "design"]) == 0
    assert main(["approve", str(job), "design"]) == 0
    records = _read(logs, session)
    headers = [record for record in records if record["type"] == "session_start"]
    assert len(headers) == 1
    assert headers[0]["agent"] == "cloud-agent"
    assert headers[0]["model"] == "grok-small"
    assert "topsecretvalue" not in headers[0]["prompt"]
    assert "api_key=" in headers[0]["prompt"]
    assert "[REDACTED]" in headers[0]["prompt"]
    commands = _commands(records)
    assert len(commands) == 2
    assert commands[0]["prompt_id"] == headers[0]["prompt_id"]
    assert commands[1]["prompt_id"] == headers[0]["prompt_id"]


def test_session_id_persists_for_the_shell(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    _enable(monkeypatch, logs)
    monkeypatch.delenv("MATERIALIZE_SESSION_ID", raising=False)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("persist me\n")
    assert main(["log", "start", "--prompt-file", str(prompt)]) == 0
    assert main(["log", "end", "--outcome", "success"]) == 0
    files = list(logs.glob("*.jsonl"))
    assert len(files) == 1
    records = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = {record["session_id"] for record in records}
    assert len(ids) == 1
    session_id = ids.pop()
    assert uuid.UUID(session_id).version == 4
    state = json.loads((logs / "shell-sessions.json").read_text(encoding="utf-8"))
    assert state[str(os.getppid())] == session_id


def test_env_values_are_not_logged(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    session = "sess-env"
    _enable(monkeypatch, logs, session)
    monkeypatch.setenv("MATERIALIZE_TEST_SECRET", SECRET_VALUE)
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", SECRET_VALUE)
    assert main(["log", "end", "--outcome", "success"]) == 0
    text = (logs / f"{session}.jsonl").read_text(encoding="utf-8")
    assert SECRET_VALUE not in text
    record = _commands(_read(logs, session))[-1]
    assert "MATERIALIZE_TEST_SECRET" in record["env_keys_set"]
    assert "R2_SECRET_ACCESS_KEY" in record["env_keys_set"]
    assert SECRET_VALUE not in json.dumps(record["env_keys_set"])


def test_stdout_tail_when_output_is_not_json():
    classified = classify_stdout("slicing jobs/clip\n", 0)
    assert "stdout_json" not in classified
    assert classified["stdout_tail"] == "slicing jobs/clip\n"
    binary = classify_stdout("", 12)
    assert binary == {"stdout_tail": "[binary 12 bytes]"}
    parsed = classify_stdout('{"ok": true}\n', 0)
    assert parsed == {"stdout_json": {"ok": True}}


def test_argparse_failure_is_logged(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-usage"
    _enable(monkeypatch, logs, session)
    with pytest.raises(SystemExit) as caught:
        main(["approve"])
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "approve" in captured.err
    record = _read(logs, session)[-1]
    assert record["exit_code"] == 2
    assert "stdout_json" not in record
    assert "approve" in record["stderr_tail"]


def test_logging_failure_does_not_change_the_command(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-isolate"
    _enable(monkeypatch, logs, session)
    job = _job(tmp_path / "clip")

    def boom(*_args, **_kwargs):
        raise RuntimeError("log disk failed")

    monkeypatch.setattr("materialize.trajectory.append_jsonl", boom)
    assert main(["approve", str(job), "design"]) == 0
    captured = capsys.readouterr()
    assert "log disk failed" not in captured.err
    assert "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload == {
        "ok": True,
        "command": "approve",
        "job": str(job),
        "status": "design_approved",
        "stage": "design",
    }
    assert (job / "job.json").is_file()


def test_setup_failure_runs_the_command_once(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    _enable(monkeypatch, logs, "sess-once")
    job = _job(tmp_path / "clip")
    calls = {"n": 0}
    import materialize.cli as cli

    real = cli._main

    def wrap(argv=None):
        calls["n"] += 1
        return real(argv)

    monkeypatch.setattr(cli, "_main", wrap)

    def boom():
        raise RuntimeError("state unreadable")

    monkeypatch.setattr("materialize.trajectory.resolve_session_id", boom)
    assert main(["approve", str(job), "design"]) == 0
    assert calls["n"] == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "design_approved"
    assert "Traceback" not in captured.err


def test_bucket_from_project_file(tmp_path, monkeypatch):
    (tmp_path / "materialize.toml").write_text(
        '[trajectory]\nbucket = "example-bucket"\nproject = "example-bucket"\n',
        encoding="utf-8",
    )
    assert resolve_bucket(tmp_path) == "example-bucket"
    ctx = git_context(tmp_path)
    assert ctx["project"] == "example-bucket"
    monkeypatch.setenv("R2_BUCKET", "other-bucket")
    assert resolve_bucket(tmp_path) == "other-bucket"
    monkeypatch.setenv("MATERIALIZE_PROJECT", "from-env")
    assert git_context(tmp_path)["project"] == "from-env"


def test_account_id_builds_the_r2_endpoint(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "example-bucket")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("R2_ACCOUNT_ID", "abc123")
    seen = {}

    def fake_client(*_args, **kwargs):
        seen.update(kwargs)
        return object()

    monkeypatch.setattr("boto3.client", fake_client)
    client, bucket = r2_client_from_env()
    assert client is not None
    assert bucket == "example-bucket"
    assert seen["endpoint_url"] == "https://abc123.r2.cloudflarestorage.com"
    assert seen["region_name"] == "auto"
    assert seen["aws_access_key_id"] == "test-key"


def test_upload_bytes_is_idempotent_on_moto():
    body = b'{"type":"session_start"}\n'
    key = "logs/agent/s.jsonl"
    with mock_aws():
        client = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        client.create_bucket(Bucket="example-bucket")
        first = upload_bytes(client, "example-bucket", key, body)
        second = upload_bytes(client, "example-bucket", key, body)
        assert first["uploaded"] is True
        assert first["unchanged"] is False
        assert second["uploaded"] is True
        assert second["unchanged"] is True
        assert second["sha256"] == hashlib.sha256(body).hexdigest()
        stored = client.get_object(Bucket="example-bucket", Key=key)["Body"].read()
        assert stored == body


def test_cli_upload_puts_the_session(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-upload"
    _enable(monkeypatch, logs, session)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("upload me\n")
    with mock_aws():
        client = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        client.create_bucket(Bucket="example-bucket")
        monkeypatch.setattr(
            "materialize.trajectory.r2_client_from_env",
            lambda: (client, "example-bucket"),
        )
        assert main(["log", "start", "--prompt-file", str(prompt)]) == 0
        capsys.readouterr()
        assert main(["log", "upload"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["upload"]["uploaded"] is True
        assert payload["upload"]["key"] == f"logs/agent/{session}.jsonl"
        local = (logs / f"{session}.jsonl").read_bytes()
        stored = client.get_object(Bucket="example-bucket", Key=f"logs/agent/{session}.jsonl")["Body"].read()
        assert stored == local
        assert b"session_start" in stored
        assert b'"type":"command"' in stored or b'"type": "command"' in stored
        again = upload_bytes(client, "example-bucket", f"logs/agent/{session}.jsonl", local)
        assert again["unchanged"] is True


def test_upload_missing_credentials_does_not_fail(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-missing"
    _enable(monkeypatch, logs, session)
    assert main(["log", "end", "--outcome", "failure", "--qa-verdict", "fail"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["outcome"] == "failure"
    assert payload["qa_verdict"] == "fail"
    assert payload["upload"]["uploaded"] is False
    assert payload["upload"]["reason"] == "missing_credentials"
    records = _read(logs, session)
    assert records[0]["type"] == "session_end"
    assert records[0]["outcome"] == "failure"
    assert records[0]["qa_verdict"] == "fail"


def test_upload_network_failure_does_not_fail(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-down"
    _enable(monkeypatch, logs, session)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("hello\n")
    assert main(["log", "start", "--prompt-file", str(prompt)]) == 0
    capsys.readouterr()

    class Down:
        def head_object(self, **_kwargs):
            raise OSError("network down")

        def put_object(self, **_kwargs):
            raise OSError("network down")

    monkeypatch.setattr("materialize.trajectory.r2_client_from_env", lambda: (Down(), "example-bucket"))
    assert main(["log", "upload"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["upload"]["uploaded"] is False
    assert payload["upload"]["reason"] == "upload_failed"
    assert (logs / f"{session}.jsonl").is_file()


def test_cli_uses_the_project_bucket(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    session = "sess-bucket"
    _enable(monkeypatch, logs, session)
    (tmp_path / "materialize.toml").write_text(
        '[trajectory]\nbucket = "example-bucket"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", SECRET_VALUE)
    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    seen = {}

    class Fake:
        def head_object(self, **_kwargs):
            raise OSError("missing")

        def put_object(self, **kwargs):
            seen["bucket"] = kwargs["Bucket"]
            seen["key"] = kwargs["Key"]
            seen["body"] = kwargs["Body"]

    def fake_client(*_args, **kwargs):
        seen["endpoint"] = kwargs.get("endpoint_url")
        return Fake()

    monkeypatch.setattr("boto3.client", fake_client)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("hi\n")
    assert main(["log", "start", "--prompt-file", str(prompt)]) == 0
    capsys.readouterr()
    assert main(["log", "upload"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["upload"]["uploaded"] is True
    assert seen["bucket"] == "example-bucket"
    assert seen["key"] == f"logs/agent/{session}.jsonl"
    assert seen["endpoint"] == "https://example.r2.cloudflarestorage.com"
    assert SECRET_VALUE not in (logs / f"{session}.jsonl").read_text(encoding="utf-8")


def test_docs_example_session_matches_the_schema():
    text = (ROOT / "docs" / "trajectory.md").read_text(encoding="utf-8")
    assert "\u2014" not in text
    assert "\u2013" not in text
    match = re.search(r"```jsonl\n(.*?)```", text, re.DOTALL)
    assert match
    records = [json.loads(line) for line in match.group(1).splitlines() if line.strip()]
    assert [record["type"] for record in records] == [
        "session_start",
        "command",
        "command",
        "session_end",
    ]
    header, good, bad, final = records
    assert header["prompt_id"] == good["prompt_id"] == final["prompt_id"]
    assert header["project"] == "example-project"
    assert header["model"] == "grok-small"
    assert "Bearer [REDACTED]" in header["prompt"]
    assert SHA_RE.fullmatch(good["head_sha"])
    assert COMMAND_FIELDS <= set(good)
    assert good["stdout_json"]["ok"] is True
    assert good["job_status_before"] == "draft"
    assert good["job_status_after"] == "design_approved"
    assert set(good["files_written"][0]) == {"path", "size", "sha256"}
    assert len(good["files_written"][0]["sha256"]) == 64
    assert bad["cmd"][2] == "[REDACTED]"
    assert bad["exit_code"] == 1
    assert final["outcome"] == "success"
    assert final["qa_verdict"] == "pass"
    assert "ghp_" not in match.group(1)
    for rel in ("docs/trajectory.md", "materialize/trajectory.py", "materialize/cli.py", "tests/test_trajectory.py"):
        body = (ROOT / rel).read_text(encoding="utf-8")
        assert "\u2014" not in body
        assert "\u2013" not in body


def _session_log(tmp_path, monkeypatch, session_id="sess-history"):
    logs = tmp_path / "traj"
    logs.mkdir()
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_DIR", str(logs))
    monkeypatch.setenv("MATERIALIZE_SESSION_ID", session_id)
    monkeypatch.chdir(tmp_path)
    path = logs / f"{session_id}.jsonl"
    path.write_bytes(b'{"type":"session_start"}\n')
    return session_id


def test_history_store_routes_trajectory_logs(tmp_path, monkeypatch):
    session_id = _session_log(tmp_path, monkeypatch)
    (tmp_path / "materialize.toml").write_text(
        '[storage.history]\nenabled = false\nbackend = "r2"\nbucket = "history-bucket"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("R2_BUCKET", "from-env")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("R2_ENDPOINT_URL", "http://127.0.0.1:9")
    disabled = upload_session(session_id)
    assert disabled["uploaded"] is False
    assert disabled["reason"] == "history_disabled"

    (tmp_path / "materialize.toml").write_text(
        '[storage.history]\nbackend = "local"\nroot = "history-data"\n',
        encoding="utf-8",
    )
    local = upload_session(session_id)
    assert local["uploaded"] is True
    assert local["backend"] == "local"
    assert "bucket" not in local
    stored = tmp_path / "history-data" / "logs" / "agent" / f"{session_id}.jsonl"
    assert stored.read_bytes() == b'{"type":"session_start"}\n'

    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)
    (tmp_path / "materialize.toml").write_text(
        '[storage.history]\nbackend = "r2"\nbucket = "history-bucket"\nregion = "us-east-1"\n',
        encoding="utf-8",
    )
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="history-bucket")
        client.create_bucket(Bucket="from-env")
        remote = upload_session(session_id)
        assert remote["uploaded"] is True
        assert remote["bucket"] == "history-bucket"
        body = client.get_object(
            Bucket="history-bucket", Key=f"logs/agent/{session_id}.jsonl"
        )["Body"].read()
        assert body == b'{"type":"session_start"}\n'
        listed = client.list_objects_v2(Bucket="from-env").get("Contents") or []
        assert listed == []
