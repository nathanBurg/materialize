"""Agent trajectory logs.

Every CLI invocation appends one JSON object to the session JSONL file.
`log start` writes the header and `log end` writes the final record, then
uploads the file. The upload uses the S3-compatible API with R2_* credentials.
It does not go through the artifact store: that client is configured with S3_*
and writes a different bucket layout. A logging or upload failure is swallowed
so the wrapped command keeps its exit code and its output.

Env values are not copied into records. The one exception is
MATERIALIZE_AGENT_PROMPT, which is the prompt body for the session header and
is redacted before it is written. MATERIALIZE_AGENT_NAME and
MATERIALIZE_AGENT_MODEL are names, not secrets, and are redacted the same way.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

from materialize.errors import CommandError

TAIL_CHARS = 8192
PROMPT_CHARS = 100_000
_REDACTED = "[REDACTED]"
_MISSING = object()
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")

_SECRET_PARTS = {
    "secret",
    "secrets",
    "password",
    "passwd",
    "token",
    "tokens",
    "credential",
    "credentials",
    "authorization",
    "private",
}

_AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
_GITHUB_TOKEN = re.compile(
    r"\b(?:ghp_|gho_|ghu_|ghs_|ghr_)[A-Za-z0-9_]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_BEARER = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9\-._~+/=]{8,}")
_SK_KEY = re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_URL_USERINFO = re.compile(r"(://[^/\s:@]+:)([^@\s/]+)@")
_KV = re.compile(
    r"(?P<q1>[\"']?)"
    r"(?P<key>[A-Za-z_][A-Za-z0-9_.-]{0,80})"
    r"(?P<q2>[\"']?)"
    r"(?P<sep>\s*[=:]\s*)"
    r"(?P<q3>[\"']?)"
    r"(?P<value>[^\s,;\"'@]+)"
)
_FLAG = re.compile(r"^--?[A-Za-z0-9][A-Za-z0-9_.-]*$")
_FLAGS_WITH_VALUES = {
    "--out",
    "--set",
    "--rules",
    "--schema",
    "--host",
    "--port",
    "--token",
    "--ttl",
    "--until",
    "--timeout",
    "--prompt-file",
    "--agent",
    "--model",
    "--outcome",
    "--qa-verdict",
}


def logging_enabled() -> bool:
    raw = os.environ.get("MATERIALIZE_TRAJECTORY_LOG")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def log_dir() -> Path:
    override = os.environ.get("MATERIALIZE_TRAJECTORY_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".materialize" / "logs" / "agent"


def redact_text(text: str) -> str:
    """Replace secret-shaped substrings. The input is already a string we decided to keep."""
    if not text:
        return text
    scrubbed = _PEM.sub(_REDACTED, text)
    scrubbed = _URL_USERINFO.sub(lambda match: f"{match.group(1)}{_REDACTED}@", scrubbed)
    scrubbed = _GITHUB_TOKEN.sub(_REDACTED, scrubbed)
    scrubbed = _AWS_ACCESS_KEY.sub(_REDACTED, scrubbed)
    scrubbed = _SK_KEY.sub(_REDACTED, scrubbed)
    scrubbed = _BEARER.sub(_redact_scheme, scrubbed)
    return _KV.sub(_redact_kv, scrubbed)


def redact_argv(argv: list[str]) -> list[str]:
    redacted: list[str] = []
    index = 0
    while index < len(argv):
        arg = str(argv[index])
        if arg.startswith("-") and "=" in arg:
            flag, value = arg.split("=", 1)
            name = flag.lstrip("-")
            if _key_is_secret(name):
                redacted.append(f"{flag}={_REDACTED}")
            else:
                redacted.append(f"{flag}={redact_text(value)}")
            index += 1
            continue
        if (
            _FLAG.match(arg)
            and "=" not in arg
            and _key_is_secret(arg.lstrip("-"))
            and index + 1 < len(argv)
        ):
            redacted.append(arg)
            redacted.append(_REDACTED)
            index += 2
            continue
        redacted.append(redact_text(arg))
        index += 1
    return redacted


def slug_from_remote(url: str) -> str | None:
    """owner/name from a git remote. Userinfo, including a token, is dropped."""
    cleaned = url.strip()
    cleaned = re.sub(r"://[^/@]+(?::[^/@]*)?@", "://", cleaned)
    if cleaned.endswith(".git"):
        cleaned = cleaned[: -len(".git")]
    github = re.search(r"github\.com[:/](?P<slug>[^/\s]+/[^/\s]+)$", cleaned)
    if github:
        return github.group("slug")
    generic = re.search(r"[:/](?P<slug>[^/\s:]+/[^/\s]+)$", cleaned)
    if generic:
        return generic.group("slug")
    return None


def resolve_bucket(cwd: Path | None = None) -> str | None:
    for key in ("R2_BUCKET", "MATERIALIZE_TRAJECTORY_BUCKET"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    config = _project_config(cwd or Path.cwd())
    bucket = config.get("bucket")
    if isinstance(bucket, str) and bucket.strip():
        return bucket.strip()
    history_bucket = _history_bucket(cwd or Path.cwd())
    if history_bucket:
        return history_bucket
    return None


def resolve_session_id() -> str:
    forced = os.environ.get("MATERIALIZE_SESSION_ID", "").strip()
    if forced:
        cleaned = _clean_id(forced)
        if cleaned:
            return cleaned
    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "shell-sessions.json"
    ppid = str(os.getppid())
    generated = str(uuid.uuid4())
    holder: dict[str, str] = {}

    def mutate(data: dict) -> dict:
        kept: dict[str, str] = {}
        for key, value in data.items():
            if not isinstance(value, str):
                continue
            if key == ppid:
                kept[key] = value
                continue
            try:
                pid = int(key)
            except ValueError:
                continue
            if _pid_alive(pid):
                kept[key] = value
        current = kept.get(ppid)
        if isinstance(current, str) and _clean_id(current):
            holder["id"] = current
            return kept
        holder["id"] = generated
        kept[ppid] = generated
        return kept

    _update_json(path, mutate)
    return holder["id"]


def upload_bytes(client, bucket: str, key: str, data: bytes) -> dict:
    """Put the object unless the existing object is already those bytes."""
    sha = hashlib.sha256(data).hexdigest()
    base = {"bucket": bucket, "key": key, "sha256": sha, "bytes": len(data)}
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:
        head = None
        if not _is_missing(exc):
            head = None
    if head is not None and _same_bytes(head, data, sha):
        return {"uploaded": True, "unchanged": True, **base}
    try:
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=data,
            ContentType="application/x-ndjson",
            Metadata={"sha256": sha},
        )
    except Exception as exc:
        return {
            "uploaded": False,
            "reason": "upload_failed",
            "error": redact_text(str(exc))[:300],
            **base,
        }
    return {"uploaded": True, "unchanged": False, **base}


def upload_session(session_id: str | None = None) -> dict:
    try:
        session_id = session_id or resolve_session_id()
        key = f"{_logs_prefix()}/{session_id}.jsonl"
        path = _log_path(session_id)
        if not path.is_file():
            return {"uploaded": False, "reason": "no_log", "key": key}
        data = path.read_bytes()
    except Exception as exc:
        return {
            "uploaded": False,
            "reason": "upload_failed",
            "error": redact_text(str(exc))[:300],
        }
    try:
        routed = _upload_through_history(key, data)
    except Exception as exc:
        return {
            "uploaded": False,
            "reason": "upload_failed",
            "key": key,
            "error": redact_text(str(exc))[:300],
        }
    if routed is not None:
        return routed
    try:
        resolved = r2_client_from_env()
    except Exception as exc:
        return {
            "uploaded": False,
            "reason": "upload_failed",
            "key": key,
            "error": redact_text(str(exc))[:300],
        }
    if resolved is None:
        return {
            "uploaded": False,
            "reason": "missing_credentials",
            "key": key,
            "missing": credential_gaps(),
        }
    client, bucket = resolved
    return upload_bytes(client, bucket, key, data)


def credential_gaps() -> list[str]:
    missing = []
    if not resolve_bucket():
        missing.append("R2_BUCKET")
    if not os.environ.get("R2_ACCESS_KEY_ID", "").strip():
        missing.append("R2_ACCESS_KEY_ID")
    if not os.environ.get("R2_SECRET_ACCESS_KEY", "").strip():
        missing.append("R2_SECRET_ACCESS_KEY")
    if not os.environ.get("R2_ENDPOINT_URL", "").strip() and not os.environ.get("R2_ACCOUNT_ID", "").strip():
        missing.append("R2_ENDPOINT_URL")
    return missing


def r2_client_from_env():
    """Return (client, bucket), or None when the bucket or credentials are incomplete.

    The secret is passed to boto3 and is not placed on the returned record.
    """
    bucket = resolve_bucket()
    key_id = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    endpoint = os.environ.get("R2_ENDPOINT_URL", "").strip()
    account = os.environ.get("R2_ACCOUNT_ID", "").strip()
    if not endpoint and account:
        endpoint = f"https://{account}.r2.cloudflarestorage.com"
    if not bucket or not key_id or not secret or not endpoint:
        return None
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=key_id,
        aws_secret_access_key=secret,
        region_name=os.environ.get("R2_REGION", "").strip() or "auto",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    return client, bucket


def git_context(cwd: Path | None = None) -> dict:
    cwd = Path(cwd or Path.cwd())
    config = _project_config(cwd)
    project = os.environ.get("MATERIALIZE_PROJECT", "").strip()
    if not project:
        configured = config.get("project")
        project = configured.strip() if isinstance(configured, str) else ""
    repo = os.environ.get("MATERIALIZE_REPO", "").strip()
    branch = None
    head_sha = None
    top_name = ""
    try:
        sha = _git(cwd, "rev-parse", "HEAD")
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            head_sha = sha
        branch_name = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        branch = branch_name or None
        top = _git(cwd, "rev-parse", "--show-toplevel")
        top_name = Path(top).name if top else ""
        if not repo:
            slug = slug_from_remote(_git(cwd, "config", "--get", "remote.origin.url"))
            repo = slug or top_name
    except Exception:
        if not repo:
            repo = top_name or cwd.name
    if not project:
        project = top_name or cwd.name
    if not repo:
        repo = top_name or cwd.name
    return {
        "project": redact_text(project) if project else None,
        "repo": redact_text(repo) if repo else None,
        "branch": redact_text(branch) if branch else None,
        "head_sha": head_sha,
    }


def run_log(args) -> dict:
    if not logging_enabled():
        return {"logged": False, "reason": "MATERIALIZE_TRAJECTORY_LOG=0"}
    action = args.log_cmd
    if action == "start":
        info = write_session_start(
            getattr(args, "prompt_file", None),
            getattr(args, "agent", None),
            getattr(args, "model", None),
        )
        return {"logged": True, "record": "session_start", **info}
    if action == "end":
        info = write_session_end(args.outcome, getattr(args, "qa_verdict", None))
        upload = upload_session(info["session_id"])
        return {"logged": True, "record": "session_end", **info, "upload": upload}
    if action == "upload":
        session_id = resolve_session_id()
        upload = upload_session(session_id)
        return {"logged": True, "record": "upload", "session_id": session_id, "upload": upload}
    raise CommandError(f"unknown log command {action}")


def write_session_start(prompt_file: Path | None, agent: str | None, model: str | None) -> dict:
    if prompt_file is not None:
        prompt = _read_prompt_file(prompt_file)
    else:
        prompt = os.environ.get("MATERIALIZE_AGENT_PROMPT")
        if prompt is None or not str(prompt).strip():
            raise CommandError("pass --prompt-file or set MATERIALIZE_AGENT_PROMPT")
    session_id = resolve_session_id()
    return _write_header(session_id, str(prompt), agent, model)


def write_session_end(outcome: str, qa_verdict: str | None) -> dict:
    session_id = resolve_session_id()
    verdict = qa_verdict.strip() if isinstance(qa_verdict, str) and qa_verdict.strip() else None
    record = {
        "type": "session_end",
        "session_id": session_id,
        "prompt_id": _prompt_id(session_id, generate=False),
        "ts": _utc_now(),
        "outcome": redact_text(outcome.strip()),
        "qa_verdict": redact_text(verdict) if verdict else None,
        **git_context(),
    }
    append_jsonl(_log_path(session_id), record)
    return {
        "session_id": session_id,
        "prompt_id": record["prompt_id"],
        "ts": record["ts"],
        "outcome": record["outcome"],
        "qa_verdict": record["qa_verdict"],
        "path": str(_log_path(session_id)),
    }


def guard(argv: list[str] | None, invoke):
    """Run invoke once. Append a trajectory record unless logging is off or setup fails."""
    if not _enabled_safely():
        return invoke(argv)
    try:
        ctx = _start_capture(_argv_list(argv))
    except Exception:
        return invoke(argv)
    saved_out, saved_err = sys.stdout, sys.stderr
    ready = False
    thrown = None
    code = 1
    try:
        ctx["stdout_tee"] = _Tee(saved_out)
        ctx["stderr_tee"] = _Tee(saved_err)
        sys.stdout = ctx["stdout_tee"]
        sys.stderr = ctx["stderr_tee"]
        ready = True
        ctx["started"] = time.perf_counter()
        try:
            result = invoke(argv)
            code = result if isinstance(result, int) else 0
        except BaseException as exc:
            thrown = exc
            code = _exit_code(exc)
    except Exception:
        if not ready:
            sys.stdout = saved_out
            sys.stderr = saved_err
            return invoke(argv)
        raise
    finally:
        sys.stdout = saved_out
        sys.stderr = saved_err
        if ready:
            try:
                _finish(ctx, code)
            except Exception:
                pass
    if thrown is not None:
        raise thrown
    return code


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def classify_stdout(text: str, binary_nbytes: int = 0) -> dict:
    redacted = redact_text(text)
    stripped = redacted.strip()
    if binary_nbytes and not stripped:
        return {"stdout_tail": f"[binary {binary_nbytes} bytes]"}
    parsed = _parse_json_output(stripped)
    if parsed is not _MISSING and not binary_nbytes:
        return {"stdout_json": parsed}
    tail = _tail(redacted)
    if binary_nbytes:
        note = f"[binary {binary_nbytes} bytes]"
        tail = f"{tail}\n{note}" if tail else note
    return {"stdout_tail": tail}


def _write_header(session_id: str, prompt: str, agent: str | None, model: str | None) -> dict:
    prompt_id = _prompt_id(session_id, generate=True)
    agent_name = _agent_name(agent)
    model_name = _model_name(model)
    host = socket.gethostname()
    record = {
        "type": "session_start",
        "session_id": session_id,
        "prompt_id": prompt_id,
        "ts": _utc_now(),
        "prompt": redact_text(_cap_prompt(prompt)),
        "agent": agent_name,
        "host": host,
        "model": model_name,
        **git_context(),
    }
    path = _log_path(session_id)
    append_jsonl(path, record)
    _write_meta(
        session_id,
        {
            "session_id": session_id,
            "prompt_id": prompt_id,
            "header_written": True,
            "agent": agent_name,
            "model": model_name,
            "host": host,
        },
    )
    return {
        "session_id": session_id,
        "prompt_id": prompt_id,
        "path": str(path),
        "ts": record["ts"],
    }


def _start_capture(argv: list[str]) -> dict:
    session_id = resolve_session_id()
    try:
        _maybe_auto_header(session_id, argv)
    except Exception:
        pass
    roots = _watch_roots(argv)
    job_path = _primary_job(argv)
    job_id, status_before = _read_job(job_path) if job_path else (None, None)
    return {
        "session_id": session_id,
        "argv": argv,
        "cwd": os.getcwd(),
        "roots": roots,
        "before": _fingerprint(roots),
        "job_path": job_path,
        "job_id": job_id,
        "status_before": status_before,
        "env_keys": list(os.environ.keys()),
        "started": time.perf_counter(),
    }


def _finish(ctx: dict, code: int) -> None:
    started = ctx.get("started", time.perf_counter())
    duration_ms = int((time.perf_counter() - started) * 1000)
    if duration_ms < 0:
        duration_ms = 0
    job_path = ctx.get("job_path")
    job_id_after, status_after = _read_job(job_path) if job_path else (None, None)
    job_id = job_id_after or ctx.get("job_id")
    stdout = ctx["stdout_tee"]
    stderr = ctx["stderr_tee"]
    record = {
        "type": "command",
        "session_id": ctx["session_id"],
        "prompt_id": _prompt_id(ctx["session_id"], generate=False),
        "ts": _utc_now(),
        **git_context(Path(ctx["cwd"])),
        "cmd": redact_argv(list(ctx["argv"])),
        "cwd": redact_text(str(ctx["cwd"])),
        "env_keys_set": sorted(str(key) for key in ctx.get("env_keys", [])),
        **classify_stdout(stdout.text(), stdout.binary_nbytes),
        "stderr_tail": _tail(redact_text(stderr.text())),
        "exit_code": int(code),
        "duration_ms": duration_ms,
        "job_id": redact_text(job_id) if job_id else None,
        "job_path": redact_text(str(job_path)) if job_path else None,
        "job_status_before": status_before_text(ctx.get("status_before")),
        "job_status_after": status_before_text(status_after),
        "files_written": _files_written(ctx.get("before") or {}, ctx.get("roots") or [], Path(ctx["cwd"])),
    }
    append_jsonl(_log_path(ctx["session_id"]), record)
    argv = ctx.get("argv") or []
    if _is_log(argv, "end") or _is_log(argv, "upload"):
        try:
            upload_session(ctx["session_id"])
        except Exception:
            pass


def status_before_text(value) -> str | None:
    if value is None:
        return None
    text = str(value)
    return redact_text(text) if text else None


def _maybe_auto_header(session_id: str, argv: list[str]) -> None:
    if _is_log(argv, "start"):
        return
    prompt = os.environ.get("MATERIALIZE_AGENT_PROMPT")
    if prompt is None or not str(prompt).strip():
        return
    meta = _read_meta(session_id)
    if meta.get("header_written"):
        return
    _write_header(session_id, str(prompt), None, None)


def _prompt_id(session_id: str, generate: bool) -> str | None:
    forced = os.environ.get("MATERIALIZE_PROMPT_ID", "").strip()
    if forced and _clean_id(forced):
        return forced
    if not generate:
        existing = _read_meta(session_id).get("prompt_id")
        if isinstance(existing, str) and existing:
            return existing
        return None
    return str(uuid.uuid4())


def _agent_name(override: str | None) -> str:
    if override and str(override).strip():
        return redact_text(str(override).strip())
    for key in ("MATERIALIZE_AGENT_NAME", "MATERIALIZE_AGENT"):
        value = os.environ.get(key, "").strip()
        if value:
            return redact_text(value)
    return socket.gethostname()


def _model_name(override: str | None) -> str | None:
    if override and str(override).strip():
        return redact_text(str(override).strip())
    for key in ("MATERIALIZE_AGENT_MODEL", "MATERIALIZE_MODEL"):
        value = os.environ.get(key, "").strip()
        if value:
            return redact_text(value)
    return None


def _read_prompt_file(path: Path) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        detail = exc.strerror or "unreadable"
        raise CommandError(f"cannot read prompt file: {detail}") from exc
    return text


def _cap_prompt(text: str) -> str:
    if len(text) <= PROMPT_CHARS:
        return text
    return text[:PROMPT_CHARS] + "\n[truncated]"


def _log_path(session_id: str) -> Path:
    return _contained(log_dir(), f"{session_id}.jsonl")


def _meta_path(session_id: str) -> Path:
    return _contained(log_dir(), f"{session_id}.meta.json")


def _contained(directory: Path, name: str) -> Path:
    root = directory.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = (root / name).resolve()
    if path.parent != root:
        raise ValueError("path escapes the log directory")
    return path


def _read_meta(session_id: str) -> dict:
    path = _meta_path(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_meta(session_id: str, meta: dict) -> None:
    path = _meta_path(session_id)

    def mutate(_current: dict) -> dict:
        return meta

    _update_json(path, mutate)


def _update_json(path: Path, mutator) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        raw = handle.read()
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        updated = mutator(data)
        handle.seek(0)
        handle.truncate()
        text = json.dumps(updated, indent=2, sort_keys=True) + "\n"
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _watch_roots(argv: list[str]) -> list[Path]:
    if not argv:
        return []
    roots: list[Path] = []
    command = argv[0]
    if command in {"approve", "retry", "slice", "publish", "print"}:
        positional = _positionals(argv[1:])
        if positional:
            roots.append(Path(positional[0]))
    elif command in {"build", "manufacture", "frame"}:
        out = _flag_value(argv, "--out")
        if out:
            roots.append(Path(out))
    if command in {"publish", "print", "manufacture"}:
        storage = os.environ.get("MATERIALIZE_STORAGE_ROOT", "").strip()
        if storage:
            roots.append(Path(storage))
    if command == "print":
        runs = os.environ.get("MATERIALIZE_RUNS", "").strip()
        if runs:
            roots.append(Path(runs))
    return roots


def _primary_job(argv: list[str]) -> str | None:
    if not argv:
        return None
    command = argv[0]
    if command in {"approve", "retry", "slice", "publish", "print"}:
        positional = _positionals(argv[1:])
        return positional[0] if positional else None
    if command in {"build", "manufacture"}:
        return _flag_value(argv, "--out")
    return None


def _positionals(argv: list[str]) -> list[str]:
    items = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg in _FLAGS_WITH_VALUES:
            skip = True
            continue
        if arg.startswith("--") and "=" in arg:
            continue
        if arg.startswith("-"):
            continue
        items.append(arg)
    return items


def _flag_value(argv: list[str], name: str) -> str | None:
    for index, arg in enumerate(argv):
        if arg == name and index + 1 < len(argv):
            return argv[index + 1]
        prefix = name + "="
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    return None


def _read_job(path_str: str | None) -> tuple[str | None, str | None]:
    if not path_str:
        return None, None
    path = Path(path_str)
    name = path.name or None
    manifest = path / "job.json"
    if not manifest.is_file():
        return name, None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return name, None
    if not isinstance(data, dict):
        return name, None
    job_name = data.get("name") or name
    status = data.get("status")
    return (str(job_name) if job_name else None, str(status) if status else None)


def _fingerprint(roots: list[Path]) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in _iter_files(roots):
        try:
            found[str(path.resolve())] = _sha256_file(path)[1]
        except OSError:
            continue
    return found


def _files_written(before: dict[str, str], roots: list[Path], cwd: Path) -> list[dict]:
    written = []
    for path in _iter_files(roots):
        try:
            resolved = path.resolve()
            size, digest = _sha256_file(path)
        except OSError:
            continue
        if before.get(str(resolved)) == digest:
            continue
        written.append(
            {
                "path": redact_text(_display_path(resolved, cwd)),
                "size": size,
                "sha256": digest,
            }
        )
    written.sort(key=lambda item: item["path"])
    return written


def _iter_files(roots: list[Path]) -> list[Path]:
    try:
        log_root = log_dir().expanduser().resolve()
    except OSError:
        log_root = None
    files: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            root = root.expanduser()
        except OSError:
            continue
        if root.is_file():
            candidates = [root]
        elif root.is_dir():
            candidates = [path for path in root.rglob("*") if path.is_file()]
        else:
            continue
        for path in candidates:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if log_root is not None and (resolved == log_root or log_root in resolved.parents):
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
    return files


def _display_path(path: Path, cwd: Path) -> str:
    try:
        return path.resolve().relative_to(cwd.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=cwd,
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=2,
    ).strip()


def _upload_through_history(key: str, data: bytes):
    """Write the log through ``[storage.history]``.

    ``None`` means no history store is configured, so the legacy R2 env path
    still applies. An explicit disabled history store does not upload, and
    ``R2_BUCKET`` does not replace the history bucket or a local history root.
    """
    from materialize.config import load_storage_settings
    from materialize.storage import open_mode

    loaded = load_storage_settings()
    history = loaded.history
    if not history.explicit and not loaded.backend:
        return None
    if not history.enabled:
        return {"uploaded": False, "reason": "history_disabled", "key": key}
    store, settings = open_mode("history", required=False)
    if store is None:
        return {
            "uploaded": False,
            "reason": "missing_credentials",
            "key": key,
            "missing": credential_gaps(),
        }
    digest = store.put(key, data)
    result = {
        "uploaded": True,
        "unchanged": False,
        "key": key,
        "sha256": digest,
        "bytes": len(data),
        "backend": settings.backend,
    }
    if settings.backend == "local":
        result["root"] = settings.root
    else:
        result["bucket"] = settings.bucket
    return result


def _history_bucket(cwd: Path) -> str | None:
    try:
        from materialize.config import load_storage_settings

        mode = load_storage_settings(cwd).history
    except Exception:
        return None
    if mode is None or not mode.bucket_set:
        return None
    bucket = mode.bucket.strip()
    return bucket or None


def _logs_prefix() -> str:
    """Trajectory objects use the history logs prefix, which inherits the shared one."""
    try:
        from materialize.config import load_storage_settings

        prefix = load_storage_settings().mode_settings("history").prefixes["logs"].strip("/")
    except Exception:
        return "logs/agent"
    return prefix or "logs/agent"


def _project_config(cwd: Path) -> dict:
    path = _project_file(cwd)
    if path is None:
        return {}
    try:
        import tomllib

        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, ValueError):
        return {}
    except Exception:
        return {}
    trajectory = data.get("trajectory") if isinstance(data, dict) else None
    project = data.get("project") if isinstance(data, dict) else None
    if not isinstance(trajectory, dict):
        trajectory = {}
    if not isinstance(project, dict):
        project = {}
    bucket = trajectory.get("bucket") or project.get("bucket")
    name = trajectory.get("project") or project.get("name")
    return {"bucket": bucket, "project": name}


def _project_file(start: Path) -> Path | None:
    try:
        current = start.resolve()
    except OSError:
        return None
    for parent in [current, *current.parents]:
        candidate = parent / "materialize.toml"
        if candidate.is_file():
            return candidate
        if (parent / ".git").exists():
            return None
    return None


def _parse_json_output(stripped: str):
    if not stripped:
        return _MISSING
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    lines = [line for line in stripped.splitlines() if line.strip()]
    parsed = []
    for line in lines:
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            return _MISSING
    if len(parsed) == 1:
        return parsed[0]
    if parsed:
        return parsed
    return _MISSING


def _tail(text: str) -> str:
    if len(text) <= TAIL_CHARS:
        return text
    return text[-TAIL_CHARS:]


def _key_is_secret(key: str) -> bool:
    norm = key.lower().replace("-", "_").strip("_")
    parts = [part for part in norm.split("_") if part]
    if any(part in _SECRET_PARTS for part in parts):
        return True
    joined = "_".join(parts)
    markers = ("api_key", "apikey", "access_key", "secret_key", "private_key")
    return any(marker in joined for marker in markers)


def _redact_scheme(match: re.Match) -> str:
    word = match.group(0).split(None, 1)[0]
    return f"{word} {_REDACTED}"


def _redact_kv(match: re.Match) -> str:
    if not _key_is_secret(match.group("key")):
        return match.group(0)
    # Bearer/Basic was already scrubbed. Leave the scheme word in place.
    if match.group("value").lower() in {"bearer", "basic"}:
        return match.group(0)
    return (
        f"{match.group('q1')}{match.group('key')}{match.group('q2')}"
        f"{match.group('sep')}{match.group('q3')}{_REDACTED}"
    )


def _clean_id(value: str) -> str | None:
    if _SESSION_ID.fullmatch(value):
        return value
    return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_missing(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            return True
    text = str(exc).lower()
    return "404" in text or "not found" in text or "nosuchkey" in text


def _same_bytes(head: dict, data: bytes, sha: str) -> bool:
    try:
        length_ok = int(head.get("ContentLength")) == len(data)
    except (TypeError, ValueError):
        length_ok = False
    meta = {str(key).lower(): str(value) for key, value in dict(head.get("Metadata") or {}).items()}
    if length_ok and meta.get("sha256") == sha:
        return True
    if not length_ok:
        return False
    etag = str(head.get("ETag", "")).strip()
    if etag.startswith("W/"):
        etag = etag[2:].strip()
    etag = etag.strip('"')
    if not etag or "-" in etag:
        return False
    return etag == hashlib.md5(data, usedforsecurity=False).hexdigest()


def _is_log(argv: list[str], action: str) -> bool:
    return len(argv) >= 2 and argv[0] == "log" and argv[1] == action


def _argv_list(argv: list[str] | None) -> list[str]:
    if argv is None:
        return [str(arg) for arg in sys.argv[1:]]
    return [str(arg) for arg in argv]


def _exit_code(exc: BaseException) -> int:
    if isinstance(exc, SystemExit):
        if isinstance(exc.code, int):
            return exc.code
        if exc.code is None:
            return 0
        return 1
    return 1


def _enabled_safely() -> bool:
    try:
        return logging_enabled()
    except Exception:
        return False


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


class _Tee:
    def __init__(self, stream):
        self._stream = stream
        self._chunks: list[str] = []
        self.binary_nbytes = 0
        raw = None
        try:
            raw = getattr(stream, "buffer", None)
        except Exception:
            raw = None
        self._buffer = _BufferTee(raw, self) if raw is not None else None

    def write(self, data):
        written = self._stream.write(data)
        try:
            if isinstance(data, str) and data:
                self._chunks.append(data)
        except Exception:
            pass
        return written

    def flush(self):
        return self._stream.flush()

    def isatty(self):
        try:
            return self._stream.isatty()
        except Exception:
            return False

    @property
    def buffer(self):
        if self._buffer is not None:
            return self._buffer
        return self._stream.buffer

    def text(self) -> str:
        return "".join(self._chunks)

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _BufferTee:
    def __init__(self, buffer, tee: _Tee):
        self._buffer = buffer
        self._tee = tee

    def write(self, data):
        written = self._buffer.write(data)
        try:
            self._tee.binary_nbytes += len(data)
        except Exception:
            pass
        return written

    def __getattr__(self, name):
        return getattr(self._buffer, name)
