"""materialize build, slice, preflight, approve, publish, print, manufacture.

By default commands print one JSON object on stdout. Progress goes to stderr.
`frame` with no --out writes the JPEG to stdout and JSON errors to stderr.
Each invocation except local `prints` also appends a trajectory record unless MATERIALIZE_TRAJECTORY_LOG=0.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from materialize.errors import CommandError


def main(argv: list[str] | None = None) -> int:
    # Local inventory must never upload trajectory records.
    actual = sys.argv[1:] if argv is None else argv
    if actual[:1] == ["prints"]:
        return _main(argv)
    try:
        from materialize.trajectory import guard
    except Exception:
        return _main(argv)
    return guard(argv, _main)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="materialize")
    sub = parser.add_subparsers(dest="cmd", required=True)

    build = sub.add_parser("build", help="build a parametric part into a job directory")
    build.add_argument("module", type=Path)
    build.add_argument("--out", type=Path, required=True)
    build.add_argument("--set", action="append", default=[], metavar="NAME=VALUE")

    approve = sub.add_parser("approve", help="approve the design or the slice")
    approve.add_argument("job", type=Path)
    approve.add_argument("stage", choices=("design", "slice"))

    retry = sub.add_parser("retry", help="return a failed job to slice_approved when the gcode hash is unchanged")
    retry.add_argument("job", type=Path)

    slice_p = sub.add_parser("slice", help="slice model.3mf with OrcaSlicer")
    slice_p.add_argument("job", type=Path)

    sub.add_parser("preflight", help="check the OrcaSlicer binary for missing shared libraries")

    bosses = sub.add_parser("verify-bosses", help="check sliced gcode keeps declared insert bosses solid")
    bosses.add_argument("job", type=Path)
    bosses.add_argument("--gcode", type=Path, help="gcode or 3MF to read; default is job.gcode.3mf")
    bosses.add_argument("--spec", type=Path, help="print.json to read; default is the job's print.json")

    publish = sub.add_parser("publish", help="copy artifacts into the configured store")
    publish.add_argument("job", type=Path)
    publish.add_argument("--plan", type=Path, help="assembly placement plan, relative to the repository")
    publish.add_argument("--allow-dirty", action="store_true", help="publish with a dirty git worktree")

    print_p = sub.add_parser("print", help="upload, start, watch, and record the outcome")
    print_p.add_argument("job", type=Path)
    print_p.add_argument("--timeout", type=float, default=float(os.environ.get("MATERIALIZE_PRINT_TIMEOUT", "600")))

    sub.add_parser("status", help="printer status through the gateway")
    sub.add_parser("pause", help="pause the current print")
    sub.add_parser("stop", help="stop the current print")

    frame = sub.add_parser("frame", help="save one camera JPEG")
    frame.add_argument("--out", type=Path)

    watch = sub.add_parser("watch", help="follow gateway status events")
    watch.add_argument("--until", default="FINISH")
    watch.add_argument("--timeout", type=float, default=600)

    mfg = sub.add_parser("manufacture", help="export a STEP or DXF machining bundle")
    mfg.add_argument("module", type=Path)
    mfg.add_argument("--out", type=Path, required=True)
    mfg.add_argument("--set", action="append", default=[], metavar="NAME=VALUE")
    mfg.add_argument("--rules", type=Path, help="rules TOML; default is the packaged generic rules")
    mfg.add_argument("--schema", choices=("AP214", "AP242"), help="STEP schema for cnc_milling; default AP214")

    view_p = sub.add_parser("view", help="serve a local 3D viewer and bucket browser at /browse",
                            description="View parts and assemblies or browse the configured store at /browse.")
    view_p.add_argument("paths", nargs="*", type=Path, help="job directories, or a directory that contains them")
    view_p.add_argument("--host", default=os.environ.get("MATERIALIZE_VIEW_HOST", "127.0.0.1"))
    view_p.add_argument("--port", type=int, default=int(os.environ.get("MATERIALIZE_VIEW_PORT", "8765")))
    view_p.add_argument("--ttl", type=int, default=300, help="presigned GET lifetime in seconds, from 30 to 604800")
    view_p.add_argument("--placement", type=Path, help="read assembly placement from local planning JSON")
    view_p.add_argument("--assembly-bundle", type=Path, action="append", default=[], metavar="DIR",
                        help="show a local assembly bundle (view.json plus GLBs) as the placement for its git_sha")
    view_p.add_argument("--proxy", action="store_true", help="stream bucket objects instead of presigning URLs")

    config_p = sub.add_parser("config", help="write project settings")
    config_sub = config_p.add_subparsers(dest="config_cmd", required=True)
    storage_p = config_sub.add_parser("storage", help="write [storage] in materialize.toml")
    storage_p.add_argument("--backend", choices=("local", "s3", "r2"))
    storage_p.add_argument("--bucket", help="bucket name; not a secret")
    storage_p.add_argument("--account-id", help="R2 account id; the endpoint is filled from it")
    storage_p.add_argument("--endpoint", help="S3 endpoint; omit for the R2 preset")
    storage_p.add_argument("--region")
    storage_p.add_argument("--root", help="local store directory")
    storage_p.add_argument("--parts-prefix", default=None)
    storage_p.add_argument("--runs-prefix", default=None)
    storage_p.add_argument("--snapshots-prefix", default=None)
    storage_p.add_argument("--history-prefix", default=None)
    storage_p.add_argument("--logs-prefix", default=None)
    storage_p.add_argument("--artifacts-backend", choices=("local", "s3", "r2"))
    storage_p.add_argument("--artifacts-root", help="local root for the artifact store")
    storage_p.add_argument("--artifacts-bucket", help="bucket for the artifact store")
    storage_p.add_argument("--no-artifacts", action="store_true", help="turn the artifact store off")
    storage_p.add_argument("--history-backend", choices=("local", "s3", "r2"))
    storage_p.add_argument("--history-root", help="local root for progress history")
    storage_p.add_argument("--history-bucket", help="bucket for progress history")
    storage_p.add_argument("--no-history", action="store_true", help="turn progress history off")
    storage_p.add_argument("--file", type=Path, help="config path; default is materialize.toml")
    storage_p.add_argument("--non-interactive", action="store_true", help="require flags instead of prompting")

    sub.add_parser("doctor", help="check storage credentials, the bucket, and SigV4")

    pull_p = sub.add_parser("pull", help="fetch a published part, slice, or commit snapshot")
    pull_p.add_argument("name", nargs="?", help="part or assembly name")
    pull_p.add_argument("--sha", help="git sha; a unique prefix of at least 7 hex characters is enough")
    pull_p.add_argument("--printer", help="also fetch slice versions for this preset")
    pull_p.add_argument("--slice", dest="slice_id", help="slice id, or a unique prefix of it")
    pull_p.add_argument("--snapshot", help="40 character commit sha to restore")
    pull_p.add_argument("--prefix", help="snapshot prefix override")
    pull_p.add_argument("--out", type=Path, help="directory to write; default is under pulled/")

    list_p = sub.add_parser("ls", help="list published parts, slice versions, and snapshots")
    list_p.add_argument("--sha", help="only this commit, or a unique prefix")

    log = sub.add_parser("log", help="record an agent trajectory session")
    log_sub = log.add_subparsers(dest="log_cmd", required=True)
    start = log_sub.add_parser("start", help="write the session header")
    start.add_argument("--prompt-file", type=Path, help="prompt text for this session")
    start.add_argument("--agent", help="agent name; default is MATERIALIZE_AGENT_NAME or the host")
    start.add_argument("--model", help="model name; default is MATERIALIZE_AGENT_MODEL when that is set")
    end = log_sub.add_parser("end", help="write the final record and upload the session log")
    end.add_argument("--outcome", required=True, help="how the session finished, for example success or failure")
    end.add_argument("--qa-verdict", help="optional QA verdict, for example pass or fail")
    log_sub.add_parser("upload", help="upload the current session log")

    from materialize.snapshot.command import add_parser as add_snapshot_parser

    add_snapshot_parser(sub)
    from materialize.backup import add_parser as add_store_parser

    add_store_parser(sub)

    verify_p = sub.add_parser("verify", help="run functional checks declared on a part module")
    verify_p.add_argument("module", type=Path)
    verify_p.add_argument("--set", action="append", default=[], help="name=value passed to the module")
    verify_p.add_argument("--out", type=Path, help="directory for verify.json")

    check_p = sub.add_parser("check", help="run playbook checks on a part or assembly module")
    check_p.add_argument("module", type=Path)
    check_p.add_argument("--set", action="append", default=[], help="name=value passed to the module")

    init_p = sub.add_parser("init", help="create a project layout, storage config, and optional snapshot hook")
    init_p.add_argument("directory", type=Path)
    init_p.add_argument("--backend", choices=("local", "s3", "r2"), default=None)
    init_p.add_argument("--bucket")
    init_p.add_argument("--account-id")
    init_p.add_argument("--endpoint")
    init_p.add_argument("--region")
    init_p.add_argument("--root", default="data/store")
    init_p.add_argument("--part", default="clip")
    init_p.add_argument("--assembly", default="rig")
    init_p.add_argument("--snapshots-prefix")
    init_p.add_argument("--artifacts-backend", choices=("local", "s3", "r2"))
    init_p.add_argument("--artifacts-root")
    init_p.add_argument("--artifacts-bucket")
    init_p.add_argument("--no-artifacts", action="store_true")
    init_p.add_argument("--history-backend", choices=("local", "s3", "r2"))
    init_p.add_argument("--history-root")
    init_p.add_argument("--history-bucket")
    init_p.add_argument("--no-history", action="store_true")
    init_p.add_argument("--hook", action="store_true", help="install a post-commit snapshot hook")
    init_p.add_argument("--force", action="store_true", help="replace an existing [storage] table")
    init_p.add_argument("--non-interactive", action="store_true", help="init never prompts; this flag is for agents")

    from materialize.partid_cli import add_parser as add_id_parser

    add_id_parser(sub)
    from materialize import annotations_cli, prints_cli

    annotations_cli.add_parser(sub)
    prints_cli.add_parser(sub)
    actual = sys.argv[1:] if argv is None else argv
    if actual[:1] == ["view"] and any(arg.split("=", 1)[0] == "--token" for arg in actual):
        view_p.error("set MATERIALIZE_VIEW_TOKEN in the environment")
    try:
        args = parser.parse_args(actual)
    except SystemExit as exc:
        if actual[:1] == ["annotations"] and exc.code == 2:
            if "--json" in actual:
                _fail("annotations", "invalid arguments")
            return 1
        raise
    if args.cmd == "annotations":
        try:
            return annotations_cli.run(args)
        except CommandError as exc:
            _fail(args.cmd, str(exc))
        except Exception:
            _fail(args.cmd, "annotation operation failed")
        return 1
    try:
        result = _dispatch(args)
    except CommandError as exc:
        _fail(args.cmd, str(exc))
        return 1
    except Exception as exc:
        _fail(args.cmd, str(exc))
        return 1
    if result is None:
        return 0
    if args.cmd == "verify-bosses":
        emit({"ok": bool(result.get("passed")), "command": args.cmd, **result})
        return 0 if result.get("passed") else 1
    ok = True
    if args.cmd in {"doctor", "check", "verify", "store"}:
        ok = bool(result.pop("ok", False))
    emit({"ok": ok, "command": args.cmd, **result})
    return 0 if ok else 1


def _dispatch(args):
    if args.cmd == "prints":
        from materialize import prints_cli

        return prints_cli.execute(args)
    if args.cmd == "build":
        from materialize.build import build, parse_sets

        return build(args.module, args.out, parse_sets(args.set))
    if args.cmd == "approve":
        from materialize import jobs

        job = jobs.approve(args.job, args.stage)
        return {"job": str(args.job), "status": job["status"], "stage": args.stage}
    if args.cmd == "retry":
        from materialize import jobs

        job = jobs.retry(args.job)
        return {"job": str(args.job), "status": job["status"]}
    if args.cmd == "slice":
        from materialize.slice import slice_job

        print(f"slicing {args.job}", file=sys.stderr)
        return slice_job(args.job)
    if args.cmd == "preflight":
        from materialize.preflight import check_orca_libraries

        return check_orca_libraries()
    if args.cmd == "verify-bosses":
        from materialize.bosscheck import verify_job

        return verify_job(args.job, args.gcode, args.spec)
    if args.cmd == "publish":
        from materialize.publish import publish
        from materialize.storage import open_mode

        store, settings = open_mode("artifacts")
        return publish(
            args.job,
            store,
            allow_dirty=args.allow_dirty,
            repo=_git_toplevel(),
            parts_prefix=settings.prefixes["parts"],
            runs_prefix=settings.prefixes["runs"],
            plan=args.plan,
        )
    if args.cmd == "print":
        from materialize import jobs
        from materialize.print_job import run
        from materialize.storage import open_mode

        job = jobs.load(args.job)
        if job["status"] != "slice_approved":
            raise CommandError(f"print requires slice_approved, job is {job['status']}")
        print(f"printing {args.job}", file=sys.stderr)
        store, settings = open_mode("artifacts", required=False)
        return run(
            args.job,
            _gateway(),
            timeout=args.timeout,
            storage=store,
            runs_prefix=settings.prefixes["runs"] if store is not None else None,
        )
    if args.cmd == "status":
        body = _gateway().status()
        return {"status": body.get("status", body)}
    if args.cmd == "pause":
        return _gateway().pause()
    if args.cmd == "stop":
        return _gateway().stop()
    if args.cmd == "frame":
        blob = _gateway().frame()
        if args.out is None:
            sys.stdout.buffer.write(blob)
            sys.stdout.buffer.flush()
            return None
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(blob)
        return {"path": str(args.out), "bytes": len(blob)}
    if args.cmd == "watch":
        final = None
        for event in _gateway().events(args.timeout):
            print(json.dumps(event), file=sys.stderr)
            final = event
            state = str(event.get("gcode_state", ""))
            if args.until and state.upper() == args.until.upper():
                break
        if final is None:
            raise CommandError("no status events before timeout")
        return {"gcode_state": final.get("gcode_state"), "event": final}
    if args.cmd == "manufacture":
        from materialize.build import parse_sets
        from materialize.manufacture import run_manufacture

        print(f"manufacturing {args.module}", file=sys.stderr)
        return run_manufacture(args.module, args.out, parse_sets(args.set), args.rules, args.schema)
    if args.cmd == "config":
        from materialize.config import configure_storage

        if args.config_cmd != "storage":
            raise CommandError(f"unknown config target {args.config_cmd}")
        return configure_storage(args)
    if args.cmd == "doctor":
        from materialize.doctor import run_doctor

        return run_doctor()
    if args.cmd == "check":
        from materialize.build import parse_sets
        from materialize.qa.run import check_path

        return check_path(args.module, parse_sets(args.set))
    if args.cmd == "verify":
        from materialize.build import load_module, parse_sets
        from materialize.glb import atomic_write, dump_json
        from materialize.verify.run import verify_module

        report = verify_module(load_module(args.module), parse_sets(args.set))
        if args.out is not None:
            atomic_write(Path(args.out) / "verify.json", dump_json(report))
            report = {**report, "report": str(Path(args.out) / "verify.json")}
        return report
    if args.cmd == "pull":
        from materialize.pull import pull_part, pull_snapshot

        if args.snapshot and args.name:
            raise CommandError("pass a part name or --snapshot, not both")
        if args.snapshot:
            store, settings = _mode("history")
            out = args.out or Path("pulled") / "snapshots" / args.snapshot
            return pull_snapshot(store, settings, args.snapshot, out, args.prefix or "")
        if not args.name:
            raise CommandError("pass a part name or --snapshot")
        store, settings = _mode("artifacts")
        sha = args.sha or _project_sha()
        out = args.out or Path("pulled") / sha / args.name
        return pull_part(store, settings, args.name, sha, out, args.printer or "", args.slice_id or "")
    if args.cmd == "ls":
        from materialize.pull import list_store

        parts = []
        snapshots = []
        artifacts = _mode("artifacts", required=False)
        if artifacts[0] is not None:
            parts = list_store(artifacts[0], artifacts[1], args.sha or "")["parts"]
        history = _mode("history", required=False)
        if history[0] is not None:
            snapshots = list_store(history[0], history[1], args.sha or "")["snapshots"]
        return {"parts": parts, "snapshots": snapshots}
    if args.cmd == "log":
        from materialize.trajectory import run_log

        return run_log(args)
    if args.cmd == "view":
        from materialize.view import open_viewer

        token = os.environ.get("MATERIALIZE_VIEW_TOKEN")
        viewer = open_viewer(args.paths, args.host, args.port, token, args.ttl, args.proxy, args.placement,
                             args.assembly_bundle)
        viewer.bind()
        info = viewer.info()
        emit({"ok": True, "command": "view", **info})
        print(f"viewer {info['url']}", file=sys.stderr)
        print(f"browse {info['browse_url']}", file=sys.stderr)
        viewer.serve()
        return None
    if args.cmd == "store":
        from materialize.backup import execute

        return execute(args)
    if args.cmd == "snapshot":
        from materialize.snapshot.command import execute

        return execute(args)
    if args.cmd == "id":
        from materialize.partid_cli import execute

        return execute(args)
    if args.cmd == "init":
        from materialize.scaffold import init_project

        return init_project(args)
    raise CommandError(f"unknown command {args.cmd}")


def _mode(name: str, required: bool = True):
    from materialize.storage import open_mode

    return open_mode(name, required=required)


def _project_sha() -> str:
    forced = os.environ.get("MATERIALIZE_GIT_SHA")
    if forced:
        return forced
    top = _git_toplevel()
    if top is not None:
        import subprocess

        try:
            out = subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=top,
                text=True,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.CalledProcessError, FileNotFoundError, OSError):
            out = ""
        if out.strip():
            return out.strip()
    from materialize.meta import git_sha

    return git_sha()


def _git_toplevel() -> Path | None:
    import subprocess

    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=Path.cwd(),
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    text = out.strip()
    return Path(text) if text else None


def _gateway():
    from materialize.gateway_api import Gateway

    return Gateway(
        os.environ.get("MATERIALIZE_GATEWAY_URL", "http://127.0.0.1:8080"),
        os.environ.get("MATERIALIZE_GATEWAY_TOKEN", ""),
    )


def emit(payload: dict) -> None:
    from materialize.config import redact_credentials

    sys.stdout.write(redact_credentials(json.dumps(payload, separators=(",", ":"))) + "\n")
    sys.stdout.flush()


def _fail(command: str, message: str) -> None:
    from materialize.config import redact_credentials

    line = redact_credentials(
        json.dumps({"ok": False, "command": command, "error": message}, separators=(",", ":"))
    )
    if command == "frame":
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    else:
        emit({"ok": False, "command": command, "error": message})
