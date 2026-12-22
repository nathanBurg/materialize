"""CLI for `materialize id`: assign part codes, issue slice IDs, resolve and list them."""

from pathlib import Path

from materialize import jobs, partid
from materialize.errors import CommandError
from materialize.idregistry import Registry, slice_settings_hash
from materialize.meta import sha256_file


def add_parser(sub) -> None:
    parser = sub.add_parser("id", help="part codes and per-slice IDs (PART-REV-SLICECHK)")
    id_sub = parser.add_subparsers(dest="id_cmd", required=True)
    assign = id_sub.add_parser("assign", help="give a part its registry code, once")
    assign.add_argument("part")
    assign.add_argument("--code", help="2 to 4 characters from the ID alphabet; default is derived from the name")
    issue = id_sub.add_parser("issue", help="issue the ID for a sliced job's commit and settings")
    issue.add_argument("job", type=Path)
    issue.add_argument("--allow-dirty", action="store_true", help="issue with a dirty git worktree")
    resolve = id_sub.add_parser("resolve", help="check an ID and show what it maps to")
    resolve.add_argument("id")
    listing = id_sub.add_parser("ls", help="list issued IDs")
    listing.add_argument("--part")


def execute(args) -> dict:
    from materialize.storage import open_mode

    store, _settings = open_mode("artifacts")
    registry = Registry(store)
    if args.id_cmd == "assign":
        from materialize.storage import ensure_conditional_put

        ensure_conditional_put(registry.store)
        return {"part": args.part, "code": registry.assign(args.part, args.code)}
    if args.id_cmd == "issue":
        return _issue(registry, args.job, args.allow_dirty)
    if args.id_cmd == "resolve":
        try:
            parsed = partid.parse_id(args.id)
        except partid.PartIdError as exc:
            raise CommandError(str(exc)) from exc
        record = registry.get(str(parsed))
        if record is None:
            raise CommandError(f"{parsed} is valid but not in the registry")
        return {"id": str(parsed), "record": record}
    if args.id_cmd == "ls":
        return {"ids": registry.list(args.part)}
    raise CommandError(f"unknown id command {args.id_cmd}")


def _repo_of(module_path: Path) -> Path:
    """The git checkout that holds the part module, not the current directory's."""
    from materialize.publish import checkout_of

    repo = checkout_of(module_path)
    if repo is None:
        raise CommandError(f"{module_path} is not inside a git checkout")
    return repo


def _issue(registry: Registry, job_dir: Path, allow_dirty: bool) -> dict:
    from materialize.build import load_module
    from materialize.publish import is_dirty
    from materialize.storage import ensure_conditional_put

    job = jobs.load(job_dir)
    if jobs.is_assembly(job_dir) or not job.get("slice"):
        raise CommandError("slice a part job before issuing its ID")
    model = Path(job_dir) / "model.3mf"
    if sha256_file(model) != job["slice"].get("model_sha256"):
        raise CommandError("model.3mf changed since the slice; slice the job again")
    module_path = Path(job["module"]).resolve()
    recorded = job.get("module_sha256")
    if not recorded:
        raise CommandError("this job has no module hash; rebuild it from a clean commit")
    if sha256_file(module_path) != recorded:
        raise CommandError("the part module changed since the build; rebuild and slice it again")
    commit = job.get("build_commit")
    if not commit:
        raise CommandError("this job has no build commit; rebuild it from a clean commit")
    module = load_module(module_path)
    rev = getattr(module, "PART_REV", None)
    if not rev:
        raise CommandError("the part module must set PART_REV before an ID can be issued")
    repo = _repo_of(module_path)
    if not allow_dirty and is_dirty(repo):
        raise CommandError("working tree is dirty; commit the design or pass --allow-dirty")
    ensure_conditional_put(registry.store)
    registry.assign(job["name"], getattr(module, "PART_CODE", None))
    artifacts = {"model.3mf": job["slice"]["model_sha256"]}
    gcode = Path(job_dir) / "job.gcode.3mf"
    if gcode.is_file():
        artifacts["job.gcode.3mf"] = sha256_file(gcode)
    record, created = registry.issue(
        job["name"], rev, module_path.relative_to(repo).as_posix(), commit,
        slice_settings_hash(job["slice"]), artifacts,
    )
    job["part_id"] = record["id"]
    jobs.save(job_dir, job)
    return {"job": str(job_dir), "id": record["id"], "created": created, "record": record}
