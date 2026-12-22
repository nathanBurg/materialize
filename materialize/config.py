"""Project storage settings.

`materialize.toml` holds the backend, bucket, endpoint, region, and key
prefixes. Secrets stay in the environment or a gitignored `.env`. Process
environment variables override `.env`, and both override the file. For a
setting that has both `S3_*` and `R2_*` names, every process-environment
value is considered before any `.env` value. Within one layer, `S3_*` wins
when it is set, and `R2_*` is the fallback.
"""

import json
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from materialize.errors import CommandError

BACKENDS = ("local", "s3", "r2")
PREFIX_NAMES = ("parts", "runs", "snapshots", "history", "logs")
DEFAULT_PREFIXES = {
    "parts": "parts",
    "runs": "runs",
    "snapshots": "snapshots",
    "history": "cad/history",
    "logs": "logs/agent",
}
PREFIX_ENV = {
    "parts": "MATERIALIZE_PARTS_PREFIX",
    "runs": "MATERIALIZE_RUNS_PREFIX",
    "snapshots": "MATERIALIZE_SNAPSHOTS_PREFIX",
    "history": "MATERIALIZE_HISTORY_PREFIX",
    "logs": "MATERIALIZE_LOGS_PREFIX",
}
_SECRET_PARTS = {
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "authorization",
}
_SECRET_MARKERS = ("access_key", "secret_key", "private_key", "api_key", "apikey")


@dataclass
class ModeConfig:
    """One storage mode. An explicit table can use its own backend, bucket, or root."""

    enabled: bool = True
    explicit: bool = False
    backend: str = ""
    bucket: str = ""
    endpoint: str = ""
    account_id: str = ""
    region: str = ""
    root: str = "data/store"
    prefixes: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PREFIXES))
    bucket_set: bool = False

    def public(self) -> dict:
        return {
            "enabled": self.enabled,
            "explicit": self.explicit,
            "backend": self.backend,
            "bucket": self.bucket,
            "endpoint": redact_credentials(self.endpoint),
            "account_id": self.account_id,
            "region": self.region,
            "root": self.root,
            "prefixes": dict(self.prefixes),
        }


@dataclass
class StorageSettings:
    backend: str = ""
    bucket: str = ""
    endpoint: str = ""
    account_id: str = ""
    region: str = ""
    root: str = "data/store"
    prefixes: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PREFIXES))
    access_key: str = ""
    secret_key: str = ""
    config_path: str = ""
    enabled: bool = True
    artifacts: ModeConfig = field(default_factory=ModeConfig)
    history: ModeConfig = field(default_factory=ModeConfig)

    def public(self) -> dict:
        """Settings that are safe to print. Credentials are presence flags only."""
        return {
            "backend": self.backend,
            "bucket": self.bucket,
            "endpoint": redact_credentials(self.endpoint),
            "account_id": self.account_id,
            "region": self.region,
            "root": self.root,
            "prefixes": dict(self.prefixes),
            "config_path": self.config_path,
            "credentials": {
                "access_key": bool(self.access_key),
                "secret_key": bool(self.secret_key),
            },
            "modes": {
                "artifacts": self.artifacts.public(),
                "history": self.history.public(),
            },
        }

    def mode_settings(self, name: str) -> "StorageSettings":
        if name not in {"artifacts", "history"}:
            raise CommandError(f"unknown storage mode {name}")
        mode = self.artifacts if name == "artifacts" else self.history
        return StorageSettings(
            backend=mode.backend or self.backend,
            bucket=mode.bucket or self.bucket,
            endpoint=mode.endpoint or self.endpoint,
            account_id=mode.account_id or self.account_id,
            region=mode.region or self.region,
            root=mode.root or self.root,
            prefixes=dict(mode.prefixes or self.prefixes),
            access_key=self.access_key,
            secret_key=self.secret_key,
            config_path=self.config_path,
            enabled=mode.enabled,
            artifacts=self.artifacts,
            history=self.history,
        )


def load_storage_settings(start: Path | None = None, *, allow_remote_env: bool = True) -> StorageSettings:
    """Resolve storage settings. Environment wins over `.env`, which wins over the file."""
    start = Path(start or Path.cwd())
    path = find_config(start)
    document = _read_toml(path) if path else {}
    _reject_secrets(document, path)
    storage = document.get("storage") if isinstance(document.get("storage"), dict) else {}
    prefixes_table = storage.get("prefixes") if isinstance(storage.get("prefixes"), dict) else {}
    dotenv = _read_dotenv(start, path)
    backend = _pick("MATERIALIZE_STORAGE", storage.get("backend"), dotenv, "").strip().lower()
    if not allow_remote_env and backend in {"r2", "s3"}:
        backend = str(storage.get("backend") or "").strip().lower()
    if backend and backend not in BACKENDS:
        raise CommandError("storage backend must be local, s3, or r2")
    bucket = _pick_any(("S3_BUCKET", "R2_BUCKET"), storage.get("bucket"), dotenv, "")
    endpoint = _pick_any(("S3_ENDPOINT_URL", "R2_ENDPOINT_URL"), storage.get("endpoint"), dotenv, "")
    account_id = _pick("R2_ACCOUNT_ID", storage.get("account_id"), dotenv, "")
    region = _pick_any(("S3_REGION", "R2_REGION"), storage.get("region"), dotenv, "")
    root = _pick("MATERIALIZE_STORAGE_ROOT", storage.get("root"), dotenv, "") or "data/store"
    prefixes = dict(DEFAULT_PREFIXES)
    for name in PREFIX_NAMES:
        file_value = prefixes_table.get(name, storage.get(f"{name}_prefix"))
        prefixes[name] = _clean_prefix(_pick(PREFIX_ENV[name], file_value, dotenv, prefixes[name]), name)
    # S3_ENDPOINT_URL, then R2_ENDPOINT_URL, then the file. Account id fills an
    # endpoint only when none of those set one.
    if backend == "r2" and not endpoint and account_id:
        endpoint = r2_endpoint(account_id)
    if backend == "r2" and not region:
        region = "auto" if _is_real_r2(endpoint) or not endpoint else "us-east-1"
    access_key = _secret("S3_ACCESS_KEY_ID", "R2_ACCESS_KEY_ID", dotenv=dotenv)
    secret_key = _secret("S3_SECRET_ACCESS_KEY", "R2_SECRET_ACCESS_KEY", dotenv=dotenv)
    settings = StorageSettings(
        backend=backend,
        bucket=bucket.strip(),
        endpoint=endpoint.strip(),
        account_id=account_id.strip(),
        region=region.strip(),
        root=root.strip() or "data/store",
        prefixes=prefixes,
        access_key=access_key,
        secret_key=secret_key,
        config_path=str(path) if path else "",
    )
    settings.artifacts = _resolve_mode("artifacts", storage.get("artifacts"), settings)
    settings.history = _resolve_mode("history", storage.get("history"), settings)
    return settings


def load_annotation_settings(settings: StorageSettings) -> StorageSettings | None:
    config = Path(settings.config_path) if settings.config_path else None
    dotenv = _read_dotenv(Path.cwd(), config)
    bucket = _pick("MATERIALIZE_ANNOTATIONS_BUCKET", None, dotenv, "").strip()
    if not bucket:
        return None
    access = _secret("MATERIALIZE_ANNOTATIONS_ACCESS_KEY_ID", dotenv=dotenv)
    secret = _secret("MATERIALIZE_ANNOTATIONS_SECRET_ACCESS_KEY", dotenv=dotenv)
    if settings.backend not in {"r2", "s3"} or not access or not secret:
        raise CommandError("a separate annotations bucket requires S3 or R2 and both annotation credentials")
    return replace(settings, bucket=bucket, access_key=access, secret_key=secret)


def history_repo_names(start: Path | None = None) -> list[str]:
    """History index names, most specific first.

    ``ls`` and ``snapshot`` both use this. ``MATERIALIZE_REPO`` wins, then
    ``[storage].repo``, then the directory that holds ``materialize.toml``.
    """
    names = []
    configured = os.environ.get("MATERIALIZE_REPO", "").strip().replace("/", "__")
    if configured:
        names.append(configured)
    path = find_config(Path(start) if start is not None else Path.cwd())
    if path is None:
        return names
    document = _read_toml(path)
    storage = document.get("storage") if isinstance(document.get("storage"), dict) else {}
    repo = str(storage.get("repo") or "").strip().replace("/", "__")
    if repo:
        names.append(repo)
    if path.parent.name:
        names.append(path.parent.name)
    return names


def r2_endpoint(account_id: str) -> str:
    account = account_id.strip()
    if not account or "/" in account or " " in account:
        raise CommandError("R2 account id must be a single token")
    return f"https://{account}.r2.cloudflarestorage.com"


def find_config(start: Path) -> Path | None:
    """First `materialize.toml` at or above `start`, stopping at the git root."""
    try:
        current = Path(start).resolve()
    except OSError:
        return None
    for parent in [current, *current.parents]:
        candidate = parent / "materialize.toml"
        if candidate.is_file():
            return candidate
        if (parent / ".git").exists():
            return None
    return None


def configure_storage(args) -> dict:
    """Write `[storage]` into materialize.toml. Flags are the agent path."""
    prompts = _prompts_allowed(bool(getattr(args, "non_interactive", False)))
    backend = (getattr(args, "backend", None) or "").strip().lower()
    if not backend:
        backend = _ask("backend (local, s3, r2)", prompts, "")
    if backend not in BACKENDS:
        raise CommandError("storage backend must be local, s3, or r2")
    bucket = (getattr(args, "bucket", None) or "").strip()
    account_id = (getattr(args, "account_id", None) or "").strip()
    endpoint = (getattr(args, "endpoint", None) or "").strip()
    region = (getattr(args, "region", None) or "").strip()
    root = (getattr(args, "root", None) or "").strip()
    if backend == "r2":
        if not bucket:
            bucket = _ask("bucket", prompts, "")
        if not account_id and not endpoint:
            account_id = _ask("R2 account id", prompts, "")
        if not endpoint and account_id:
            endpoint = r2_endpoint(account_id)
        if not region:
            region = "auto"
    elif backend == "s3":
        if not bucket:
            bucket = _ask("bucket", prompts, "")
        if not region:
            region = "us-east-1"
    else:
        if not root:
            root = _ask("local root", prompts, "data/store") or "data/store"
    if backend in {"s3", "r2"} and not bucket:
        raise CommandError("bucket is required for s3 and r2")
    if backend == "r2" and not endpoint:
        raise CommandError("r2 requires --account-id or --endpoint")
    if endpoint and "@" in endpoint.split("://", 1)[-1]:
        raise CommandError("endpoint must not embed credentials")
    prefixes = dict(DEFAULT_PREFIXES)
    for name in PREFIX_NAMES:
        given = getattr(args, f"{name}_prefix", None)
        if given:
            prefixes[name] = _clean_prefix(given, name)
    path = Path(getattr(args, "file", None) or "") if getattr(args, "file", None) else None
    if path is None:
        found = find_config(Path.cwd())
        path = found or (Path.cwd() / "materialize.toml")
    document = _read_toml(path) if path.is_file() else {}
    storage_table = {
        "backend": backend,
        "bucket": bucket,
        "endpoint": endpoint,
        "account_id": account_id,
        "region": region,
        "root": root or "data/store",
        "prefixes": prefixes,
    }
    artifacts = _mode_table(args, "artifacts")
    history = _mode_table(args, "history")
    if artifacts is not None:
        storage_table["artifacts"] = artifacts
    if history is not None:
        storage_table["history"] = history
    document["storage"] = storage_table
    _reject_secrets(document, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_toml(document))
    example = path.parent / ".env.example"
    if not example.exists():
        example.write_text(_env_example(backend))
    return {
        "path": str(path),
        "backend": backend,
        "bucket": bucket,
        "endpoint": redact_credentials(endpoint),
        "account_id": account_id,
        "region": region,
        "root": root or "data/store",
        "prefixes": prefixes,
        "env_example": str(example),
    }


def _resolve_mode(name: str, table, parent: StorageSettings) -> ModeConfig:
    explicit = isinstance(table, dict)
    table = table if explicit else {}
    if table.get("enabled") is False:
        enabled = False
    else:
        enabled = True
    nested = table.get("prefixes") if isinstance(table.get("prefixes"), dict) else {}
    owned = ("parts", "runs") if name == "artifacts" else ("snapshots", "history", "logs")
    prefixes = dict(parent.prefixes)
    for key in owned:
        env_value = os.environ.get(PREFIX_ENV[key], "").strip()
        if env_value:
            prefixes[key] = _clean_prefix(env_value, key)
        elif key in nested and str(nested[key]).strip():
            prefixes[key] = _clean_prefix(str(nested[key]), key)
    backend = str(table.get("backend") or parent.backend or "").strip().lower()
    if backend and backend not in BACKENDS:
        raise CommandError(f"{name} backend must be local, s3, or r2")
    return ModeConfig(
        enabled=enabled,
        explicit=explicit,
        backend=backend,
        bucket=str(table.get("bucket") or parent.bucket or "").strip(),
        endpoint=str(table.get("endpoint") or parent.endpoint or "").strip(),
        account_id=str(table.get("account_id") or parent.account_id or "").strip(),
        region=str(table.get("region") or parent.region or "").strip(),
        root=str(table.get("root") or parent.root or "data/store").strip() or "data/store",
        prefixes=prefixes,
        bucket_set=bool(str(table.get("bucket") or "").strip()),
    )


def _mode_table(args, name: str) -> dict | None:
    backend = getattr(args, f"{name}_backend", None)
    root = getattr(args, f"{name}_root", None)
    bucket = getattr(args, f"{name}_bucket", None)
    disabled = bool(getattr(args, f"no_{name}", False))
    if not any([backend, root, bucket, disabled]):
        return None
    table = {"enabled": not disabled}
    if backend:
        table["backend"] = str(backend).strip().lower()
    if root:
        table["root"] = str(root).strip()
    if bucket:
        table["bucket"] = str(bucket).strip()
    return table


def render_toml(data: dict) -> str:
    chunks = [_render_table(data, "")]
    text = "\n".join(chunk for chunk in chunks if chunk)
    if not text.endswith("\n"):
        text += "\n"
    return text


def _render_table(data: dict, prefix: str) -> str:
    if not isinstance(data, dict):
        raise CommandError(f"{prefix or 'materialize.toml'} must be a table")
    scalars = []
    tables = []
    for key, value in data.items():
        _bare_key(str(key))
        if isinstance(value, dict):
            tables.append((str(key), value))
        else:
            scalars.append((str(key), value))
    lines = []
    if prefix:
        lines.append(f"[{prefix}]")
    for key, value in scalars:
        lines.append(f"{key} = {_format_toml(value)}")
    blocks = []
    if lines and any(line != f"[{prefix}]" for line in lines):
        blocks.append("\n".join(lines))
    elif lines and not prefix:
        blocks.append("\n".join(lines))
    for key, value in tables:
        child = f"{prefix}.{key}" if prefix else key
        rendered = _render_table(value, child)
        if rendered:
            blocks.append(rendered)
    return "\n\n".join(blocks)


def _format_toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_toml(item) for item in value) + "]"
    raise CommandError(f"cannot write {type(value).__name__} into materialize.toml")


def _bare_key(key: str) -> None:
    if not key or not key.replace("_", "a").isalnum() or key[0].isdigit():
        raise CommandError(f"invalid config key {key!r}")


def _read_toml(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {}
    try:
        import tomllib

        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise CommandError(f"could not read {path}: {exc}") from exc
    except Exception as exc:
        raise CommandError(f"could not parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CommandError(f"{path} must be a TOML table")
    return data


def _read_dotenv(start: Path, config: Path | None) -> dict:
    """KEY=VALUE pairs for unset process variables. Existing environment wins."""
    candidates = []
    if config is not None:
        candidates.append(config.parent / ".env")
    candidates.append(Path(start) / ".env")
    found: dict[str, str] = {}
    seen = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CommandError(f"could not read {path}: {exc}") from exc
        for key, value in _parse_dotenv(text).items():
            found.setdefault(key, value)
    return found


def _parse_dotenv(text: str) -> dict[str, str]:
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def configured_prefix(name: str, start: Path | None = None) -> str:
    """Key prefix from resolved storage settings. Writers and readers share this."""
    if name not in DEFAULT_PREFIXES:
        raise CommandError(f"unknown storage prefix {name}")
    return load_storage_settings(start).prefixes[name]


def redact_credentials(text: str) -> str:
    """Drop userinfo from URLs so doctor and other commands cannot print it.

    ``urllib`` parses a normal URL. ``#``, ``?``, ``[``, and ``]`` are
    delimiters there, so a password that contains one of them is masked from
    ``://`` through the last ``@`` before the host. A second ``://`` starts
    another URL. A quote or a space ends the URL once the host is known, and
    stays inside the password when the host is still ahead. After a ``user:``
    colon, a ``/`` or a space stays inside the password until ``@host``.
    ``:digits/`` is a port, not a password. An ``@`` in the path, or a later
    email, is not userinfo.
    """
    if not text:
        return text
    if "://" in text:
        text = _redact_embedded(text)
    return _redact_bare_userinfo(text)


def _split_url(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _redact_url(url: str) -> str | None:
    """Replace userinfo. ``None`` means this slice has no userinfo to hide."""
    parts = _split_url(url)
    if parts is not None and parts.scheme and parts.hostname:
        try:
            has_userinfo = parts.username is not None or parts.password is not None
            port = parts.port
        except ValueError:
            has_userinfo = False
            port = None
        if has_userinfo:
            host = parts.hostname
            if ":" in host:
                host = f"[{host}]"
            if port is not None:
                host = f"{host}:{port}"
            rebuilt = urlunsplit((parts.scheme, f"[REDACTED]@{host}", parts.path, parts.query, parts.fragment))
            # urllib folds a later URL into the path or the host. Keep scanning.
            if "://" not in rebuilt[rebuilt.find("://") + 3 :]:
                return rebuilt
    return _mask_userinfo(url)


def _mask_userinfo(url: str) -> str | None:
    """Mask ``://`` through the last ``@`` before the host when urllib cannot."""
    sep = url.lower().find("://")
    if sep < 0:
        return None
    best_at = None
    index = sep + 3
    limit = len(url)
    while index < limit:
        if url.lower().startswith("://", index):
            break
        if url[index] == "@":
            if _host_end(url, index + 1) is not None:
                best_at = index
        index += 1
    if best_at is None:
        return None
    return url[: sep + 3] + "[REDACTED]@" + url[best_at + 1 :]


def _redact_embedded(text: str) -> str:
    """Redact each URL inside a message or a JSON document.

    A quote after the host ends a JSON string. A quote before the host is
    part of the password. A backslash escapes the next character, so a JSON
    ``\\"`` inside a password stays in that URL.
    """
    pieces = []
    index = 0
    while True:
        sep = text.lower().find("://", index)
        if sep < 0:
            pieces.append(text[index:])
            break
        scheme = sep
        while scheme > 0 and (text[scheme - 1].isalnum() or text[scheme - 1] in "+.-"):
            scheme -= 1
        end = _url_end(text, sep + 3)
        if end is None:
            pieces.append(text[index : sep + 3])
            index = sep + 3
            continue
        redacted = _redact_url(text[scheme:end])
        if redacted is None:
            pieces.append(text[index : sep + 3])
            index = sep + 3
            continue
        pieces.append(text[index:scheme])
        pieces.append(redacted)
        index = end
    return "".join(pieces)


def _url_end(text: str, auth_start: int) -> int | None:
    """Index just after the host when this URL carries userinfo.

    Before a ``user:`` colon, ``/`` starts the path, so ``three@0.160.0`` and
    a later email are left alone. After that colon, ``/`` and spaces stay in
    the password until ``@host``. A quote, a newline, or another ``://``
    ends the URL. ``:digits/`` is a port.
    """
    best = None
    index = auth_start
    limit = len(text)
    in_password = False
    while index < limit:
        if text.lower().startswith("://", index):
            break
        char = text[index]
        if char in "\r\n":
            break
        if char == "/":
            if not in_password:
                break
            index += 1
            continue
        if char.isspace():
            if best is not None or not in_password or not _host_follows(text, index + 1, slash_ends=False):
                break
            index += 1
            continue
        if char == '"':
            if best is not None or not _host_follows(text, index + 1, slash_ends=True):
                break
            index += 1
            continue
        if char == "\\" and index + 1 < limit:
            index += 2
            continue
        if char == ":" and best is None and not _is_port(text, index):
            in_password = True
        if char == "@":
            host_end = _host_end(text, index + 1)
            if host_end is not None:
                best = host_end
                in_password = False
        index += 1
    return best


def _is_port(text: str, colon: int) -> bool:
    """True when ``colon`` is ``:digits`` ending the authority, not a password."""
    index = colon + 1
    limit = len(text)
    if index >= limit or not text[index].isdigit():
        return False
    while index < limit and text[index].isdigit():
        index += 1
    return index == limit or text[index] in "/?#\r\n\"" or text[index].isspace()


def _host_follows(text: str, start: int, *, slash_ends: bool) -> bool:
    """True when this quote or space is still inside the password.

    The host's ``@`` has to arrive before another quote, a newline, or a
    second URL. A slash ends the search for a quote, so a JSON string closed
    at ``file.example"`` does not swallow ``owner@example.com``. A slash
    stays inside a password that already passed a ``user:`` colon.
    """
    index = start
    limit = len(text)
    while index < limit:
        if text[index] in '\r\n"' or text.lower().startswith("://", index):
            return False
        if slash_ends and text[index] == "/":
            return False
        if text[index] == "@" and _host_end(text, index + 1) is not None:
            return True
        index += 1
    return False


def _redact_bare_userinfo(text: str) -> str:
    """Mask ``user:password@host`` that has no scheme.

    A URL's ``://`` form is handled above. This pass covers ``ak:se/cret@acct``
    and ``user:pa/ss@host``. ``:digits/`` is still a port, and an email with
    no colon is left as written.
    """
    pieces = []
    index = 0
    limit = len(text)
    while index < limit:
        at = text.find("@", index)
        if at < 0:
            pieces.append(text[index:])
            break
        host_end = _host_end(text, at + 1)
        user_start = None if host_end is None else _bare_user_start(text, at)
        if user_start is None:
            pieces.append(text[index : at + 1])
            index = at + 1
            continue
        pieces.append(text[index:user_start])
        pieces.append("[REDACTED]@")
        pieces.append(text[at + 1 : host_end])
        index = host_end
    return "".join(pieces)


def _bare_user_start(text: str, at: int) -> int | None:
    """Index of the user in ``user:password@``, or None when this ``@`` is not one."""
    index = at - 1
    colon = None
    while index >= 0:
        if text.startswith("://", index):
            break
        char = text[index]
        if char in '\r\n"':
            break
        if char == ":":
            if _is_port(text, index):
                break
            colon = index
            break
        index -= 1
    if colon is None:
        return None
    user_start = colon
    while user_start > 0 and (text[user_start - 1].isalnum() or text[user_start - 1] in "._-+"):
        user_start -= 1
    if user_start == colon:
        return None
    if text[max(0, user_start - 3) : user_start] == "://":
        return None
    return user_start


def _host_end(text: str, start: int) -> int | None:
    limit = len(text)
    if start >= limit:
        return None
    if text[start] == "[":
        close = text.find("]", start + 1)
        if close < 0:
            return None
        end = close + 1
    else:
        end = start
        while end < limit and (text[end].isalnum() or text[end] in ".-"):
            end += 1
        if end == start:
            return None
    if end < limit and text[end] == ":":
        port = end + 1
        while port < limit and text[port].isdigit():
            port += 1
        if port > end + 1:
            end = port
    return end


def _pick(env_name: str, file_value, dotenv: dict, default: str) -> str:
    return _pick_any((env_name,), file_value, dotenv, default)


def _pick_any(env_names: tuple[str, ...], file_value, dotenv: dict, default: str) -> str:
    """Process env, then `.env`, then the file. Every name is tried in each layer."""
    for name in env_names:
        env = os.environ.get(name)
        if env is not None and env.strip():
            return env.strip()
    for name in env_names:
        dotted = dotenv.get(name)
        if dotted is not None and str(dotted).strip():
            return str(dotted).strip()
    if file_value is None:
        return default
    text = str(file_value).strip()
    return text or default


def _secret(*names: str, dotenv: dict) -> str:
    for name in names:
        env = os.environ.get(name)
        if env:
            return env
    for name in names:
        if dotenv.get(name):
            return str(dotenv[name])
    return ""


def _clean_prefix(value: str, name: str) -> str:
    text = str(value or "").strip().strip("/")
    if not text:
        raise CommandError(f"{name} prefix is empty")
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise CommandError(f"invalid {name} prefix {value!r}")
    return text


def _is_real_r2(endpoint: str) -> bool:
    host = endpoint.split("://", 1)[-1].split("/", 1)[0].lower()
    return host.endswith(".r2.cloudflarestorage.com")


def _secret_key(key: str) -> bool:
    norm = key.lower().replace("-", "_").strip("_")
    parts = [part for part in norm.split("_") if part]
    if any(part in _SECRET_PARTS for part in parts):
        return True
    joined = "_".join(parts)
    return any(marker in joined for marker in _SECRET_MARKERS)


def _reject_secrets(data, path: Path | None) -> None:
    found = _find_secrets(data, "")
    if found:
        where = str(path) if path else "materialize.toml"
        raise CommandError(f"secrets do not belong in {where}: {', '.join(found)}")


def _find_secrets(data, prefix: str) -> list[str]:
    found = []
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if _secret_key(str(key)):
                found.append(path)
            else:
                found.extend(_find_secrets(value, path))
    return found


def _prompts_allowed(non_interactive: bool) -> bool:
    if non_interactive:
        return False
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _ask(label: str, prompts: bool, default: str) -> str:
    if not prompts:
        if default:
            return default
        raise CommandError(f"{label} is required; pass it as a flag")
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{label}{suffix}: ").strip()
    except EOFError as exc:
        raise CommandError(f"{label} is required; pass it as a flag") from exc
    return value or default


def _env_example(backend: str) -> str:
    lines = [
        "# Secrets for materialize storage. This file is an example.",
        "# Copy it to .env and fill the values there. .env is gitignored.",
        "# Do not put these values in materialize.toml.",
        "",
    ]
    if backend == "local":
        lines.append("# Local storage needs no credentials.")
        lines.append("")
        return "\n".join(lines)
    if backend == "r2":
        lines.extend(
            [
                "R2_ACCESS_KEY_ID=",
                "R2_SECRET_ACCESS_KEY=",
                "# Optional when materialize.toml already has the account id and bucket.",
                "R2_ACCOUNT_ID=",
                "R2_BUCKET=",
                "",
            ]
        )
        return "\n".join(lines)
    lines.extend(
        [
            "S3_ACCESS_KEY_ID=",
            "S3_SECRET_ACCESS_KEY=",
            "S3_BUCKET=",
            "S3_REGION=us-east-1",
            "# S3_ENDPOINT_URL=http://127.0.0.1:9000",
            "",
        ]
    )
    return "\n".join(lines)
