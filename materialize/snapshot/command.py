"""CLI for `materialize snapshot`."""

import argparse
import json
import os
import sys
from pathlib import Path

from materialize.errors import CommandError
from materialize.snapshot import gitio
from materialize.snapshot.backend import (
    LocalExport, R2Export, clean_prefix, create_object, r2_bucket, r2_client, read_object, write_file,
)
from materialize.snapshot.gitio import is_materialize_hook
from materialize.snapshot.service import snapshot_commits

R2_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")


def add_parser(sub) -> None:
    parser = sub.add_parser(
        "snapshot",
        help="snapshot a hardware repo commit to R2 or a local export directory",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default=None,
        help="commit sha, or install-hook",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="git checkout to read (default: .)")
    parser.add_argument("--commit", default=None, help="commit to snapshot (default: HEAD, or the positional sha)")
    parser.add_argument(
        "--backfill",
        nargs="?",
        const="HEAD",
        default=None,
        metavar="REV_RANGE",
        help="snapshot every commit reachable from HEAD, or from a git rev-list range",
    )
    parser.add_argument("--track", help="one track name from the track-to-prefix map")
    parser.add_argument(
        "--map",
        action="append",
        default=None,
        metavar="TRACK=PREFIX",
        help="track-to-prefix entry, repeatable. Example: assembly=cad/v0/assembly",
    )
    parser.add_argument("--pr", type=_pr_number, help="pull request number recorded in commit_meta.json")
    parser.add_argument("--prefix", help="snapshot prefix when --map is omitted (default: history/<repo>/snapshots)")
    parser.add_argument("--include", action="append", help="repeatable path prefix; . includes everything")
    parser.add_argument("--repo-name", help="history index directory name; default is the checkout directory")
    parser.add_argument("--backend", choices=("r2", "local"), help="override the configured history backend")
    parser.add_argument("--export-dir", type=Path, help="local backend root. Writes <dir>/<full sha>/")
    parser.add_argument("--config", type=Path, help="JSON written by install-hook")
    parser.add_argument(
        "--if-enabled",
        action="store_true",
        help="exit 0 without writing when history storage is turned off",
    )


def execute(args) -> dict | None:
    if args.action == "install-hook":
        if args.backfill:
            raise CommandError("install-hook does not take --backfill")
        return install_hook(args)
    settings = _settings(args)
    if settings is None:
        # The post-commit hook uses this flag. A commit should not grow a JSON line.
        return None
    destination = settings.export_dir or settings.storage_root
    if settings.backend == "r2":
        destination = f"s3://{settings.bucket}"
    print(f"snapshot destination {destination}", file=sys.stderr)
    if args.backfill:
        commits = gitio.rev_list(settings.repo, args.backfill)
    else:
        commits = [gitio.resolve_commit(settings.repo, args.commit or args.action or "HEAD")]
    if settings.backend == "r2":
        from materialize.storage import build_s3_client

        settings.client = build_s3_client(settings.remote_settings) if settings.remote_settings else r2_client()
    results = snapshot_commits(
        settings.repo,
        commits,
        settings.tracks,
        _backend_factory(settings),
        settings.pull_request,
        settings.includes,
    )
    for item in results:
        print(f"snapshot {item['sha']} {item['track']} {item['action']}", file=sys.stderr)
    history = _record_history(settings, results)
    return {"backend": settings.backend, "commits": results, "history": history}


def install_hook(args) -> dict:
    settings = _settings(args)
    git_dir = gitio.git_dir(settings.repo)
    hook = gitio.hooks_directory(settings.repo) / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    if hook.exists() and not is_materialize_hook(hook.read_text(errors="replace")):
        raise CommandError("post-commit hook already exists and is not a materialize snapshot hook")
    config_path = git_dir / "materialize-snapshot.json"
    config_path.write_text(_config_text(settings))
    hook.write_text(gitio.hook_script(with_config=True))
    hook.chmod(0o755)
    return {
        "hook": str(hook),
        "config": str(config_path),
        "backend": settings.backend,
        "tracks": settings.tracks,
    }


class _Settings:
    def __init__(
        self,
        repo: Path,
        tracks: dict[str, str],
        backend: str,
        export_dir: Path | None,
        pull_request,
        repo_name: str,
        history_prefix: str,
        storage_root: Path | None,
    ):
        self.repo = repo
        self.tracks = tracks
        self.backend = backend
        self.export_dir = export_dir
        self.pull_request = pull_request
        self.repo_name = repo_name
        self.history_prefix = history_prefix
        self.storage_root = storage_root
        self.client = None
        self.bucket = None
        self.remote_settings = None


def _settings(args) -> _Settings | None:
    from materialize.config import load_storage_settings, r2_endpoint

    repo = gitio.toplevel(Path(args.repo))
    storage = load_storage_settings(repo, allow_remote_env=False).mode_settings("history")
    if not storage.enabled:
        if args.if_enabled and args.action != "install-hook":
            return None
        raise CommandError("history storage is turned off in materialize.toml")
    config = _read_config(args.config) if args.config else {}
    backend = args.backend or config.get("backend")
    export_value = args.export_dir or config.get("export_dir")
    export_dir = Path(export_value).resolve() if export_value else None
    if args.pr is not None:
        pull_request = args.pr
    else:
        pull_request = config.get("pull_request")
    storage_root = Path(storage.root).resolve() if storage.backend == "local" else None
    history_prefix = storage.prefixes["history"]
    remote = storage.backend in {"s3", "r2"}
    remote_settings = None
    if args.export_dir and not args.backend:
        backend = "local"
    if backend is None:
        if export_dir is not None or storage_root is not None:
            backend = "local"
        elif remote:
            backend = "r2"
        else:
            raise CommandError("pass --backend r2 with R2_* set, or --backend local with --export-dir")
    if backend == "local":
        if export_dir is None and storage_root is None:
            raise CommandError("local backend requires --export-dir or MATERIALIZE_STORAGE=local")
    elif backend == "r2":
        if export_dir is not None:
            raise CommandError("--backend r2 conflicts with a local export directory")
        if storage_root is not None and args.backend != "r2":
            raise CommandError("local history conflicts with remote snapshot config; pass --backend r2 to upload")
        if remote or storage.history.bucket_set:
            if not remote:
                storage.backend = "r2"
            if storage.backend == "r2" and not storage.endpoint:
                storage.endpoint = r2_endpoint(storage.account_id)
            if not (storage.bucket and storage.access_key and storage.secret_key):
                raise CommandError("set the history bucket and storage credentials")
            remote_settings = storage
        else:
            missing = [name for name in R2_ENV if not os.environ.get(name)]
            if missing:
                raise CommandError("set " + ", ".join(missing))
    else:
        raise CommandError("snapshot backend must be local or r2")
    explicit_name = (getattr(args, "repo_name", None) or "").strip()
    if explicit_name:
        repo_name = explicit_name
    else:
        from materialize.config import history_repo_names

        names = history_repo_names(repo)
        repo_name = names[0] if names else repo.name
    from materialize.snapshot.history import check_repo_name, snapshot_prefix

    repo_name = check_repo_name(repo_name)
    configured_prefix = storage.prefixes["snapshots"]
    default_prefix = (
        snapshot_prefix(history_prefix, repo_name) if configured_prefix == "snapshots" else configured_prefix
    )
    tracks = _tracks(args, config, default_prefix)
    if len(tracks) > 1 and backend == "local" and export_dir is not None:
        raise CommandError("a local export directory holds one track; pass --track")
    includes = args.include if args.include is not None else config.get("include", [])
    if not isinstance(includes, list) or any(not isinstance(item, str) for item in includes):
        raise CommandError("snapshot include must be a list of path prefixes")
    settings = _Settings(
        repo,
        tracks,
        backend,
        export_dir,
        pull_request,
        repo_name,
        history_prefix,
        None if export_dir is not None else storage_root,
    )
    if backend == "r2":
        settings.remote_settings = remote_settings
        settings.bucket = storage.bucket if remote_settings else r2_bucket()
    settings.preserve_prefix = (
        not args.map and not config.get("tracks") and not args.prefix and not config.get("prefix")
        and configured_prefix == "snapshots"
    )
    settings.includes = [item if item == "." else clean_prefix(item) for item in includes]
    return settings


def _tracks(args, config: dict, default_prefix: str) -> dict[str, str]:
    if args.map:
        tracks = {}
        for item in args.map:
            name, separator, prefix = item.partition("=")
            if not separator or not name or not prefix:
                raise CommandError("--map must be TRACK=PREFIX")
            tracks[name] = clean_prefix(prefix)
    else:
        raw = config.get("tracks") or {}
        if isinstance(raw, dict) and raw:
            tracks = {str(name): clean_prefix(str(prefix)) for name, prefix in raw.items()}
        else:
            prefix = getattr(args, "prefix", None) or config.get("prefix") or default_prefix
            tracks = {"default": clean_prefix(str(prefix))}
    selected = args.track or (None if args.map else config.get("track"))
    if selected:
        if selected not in tracks:
            raise CommandError(f"unknown track {selected}")
        tracks = {selected: tracks[selected]}
    return tracks


def _backend_factory(settings: _Settings):
    def factory(_track: str, prefix: str):
        if settings.backend == "local":
            if settings.export_dir is not None:
                return LocalExport(settings.export_dir)
            return LocalExport(Path(settings.storage_root) / prefix)
        return R2Export(settings.client, settings.bucket, prefix)

    return factory


def _record_history(settings: _Settings, results: list[dict]) -> dict:
    from materialize.snapshot.history import update_index

    additions = [
        {
            "sha": item["sha"],
            "prefix": item["files_prefix"],
            "track": item["track"],
            "subject": item.get("subject") or "",
            "parents": item.get("parents") or [],
        }
        for item in results
    ]
    if settings.backend == "local":
        root = settings.export_dir or settings.storage_root
        reader, writer = _file_io(Path(root))
    else:
        reader, writer = _object_io(settings)
    refs = [
        {
            "sha": item["sha"],
            "branches": item.get("branches") or [],
            "pull_request": item.get("pull_request"),
        }
        for item in results
    ]
    return update_index(
        reader, writer, settings.history_prefix, settings.repo_name, additions, refs,
        preserve_prefix=settings.preserve_prefix,
    )


def _file_io(root: Path):
    def read(key: str):
        path = root.joinpath(*key.split("/"))
        if not path.is_file():
            return None
        return path.read_bytes()

    def write(key: str, data: bytes, *, immutable=False) -> None:
        write_file(root.joinpath(*key.split("/")), data, overwrite=not immutable)

    return read, write


def _object_io(settings: _Settings):
    def read(key: str):
        return read_object(settings.client, settings.bucket, key)

    def write(key: str, data: bytes, *, immutable=False) -> None:
        if immutable:
            create_object(settings.client, settings.bucket, key, data)
        else:
            settings.client.put_object(Bucket=settings.bucket, Key=key, Body=data)

    return read, write


def _read_config(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandError(f"could not read snapshot config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CommandError(f"snapshot config {path} must be a JSON object")
    return data


def _config_text(settings: _Settings) -> str:
    track = next(iter(settings.tracks)) if len(settings.tracks) == 1 else None
    document = {
        "backend": settings.backend,
        "export_dir": str(settings.export_dir) if settings.export_dir else None,
        "pull_request": settings.pull_request,
        "track": track,
        "tracks": settings.tracks,
        "include": settings.includes,
    }
    return json.dumps(document, indent=2) + "\n"


def _pr_number(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("PR number must be an integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("PR number must be 1 or greater")
    return number
