"""Job manifest on disk.

Statuses: draft, design_approved, slice_approved, queued, printing, done, failed.
The gateway is only asked to start a job that is slice_approved.
"""

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from materialize.errors import CommandError

TRANSITIONS = {
    ("draft", "design_approved"),
    ("design_approved", "slice_approved"),
    ("slice_approved", "design_approved"),
    ("queued", "design_approved"),
    ("slice_approved", "queued"),
    ("queued", "printing"),
    ("queued", "slice_approved"),
    ("queued", "failed"),
    ("printing", "done"),
    ("printing", "failed"),
    ("failed", "slice_approved"),
}


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def job_path(job_dir: Path) -> Path:
    return Path(job_dir) / "job.json"


def load(job_dir: Path) -> dict:
    path = job_path(job_dir)
    if not path.is_file():
        raise CommandError(f"no job.json in {job_dir}")
    return json.loads(path.read_text())


def save(job_dir: Path, job: dict) -> None:
    path = job_path(job_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    job["updated_at"] = now()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(job, indent=2) + "\n")
    tmp.replace(path)


def create(job_dir: Path, name: str, module: str, params: dict) -> dict:
    job_dir = Path(job_dir)
    path = job_path(job_dir)
    if path.is_file():
        current = load(job_dir)
        if current["status"] == "printing":
            raise CommandError("a print is in progress; stop it before rebuilding")
    job = {
        "name": name,
        "status": "draft",
        "module": module,
        "params": params,
        "slice": None,
    }
    gcode = job_dir / "job.gcode.3mf"
    if gcode.exists():
        gcode.unlink()
    slice_out = job_dir / "slice_out"
    if slice_out.exists():
        shutil.rmtree(slice_out)
    save(job_dir, job)
    return load(job_dir)


def transition(job_dir: Path, status: str) -> dict:
    job = load(job_dir)
    if job["status"] == status:
        return job
    pair = (job["status"], status)
    if pair not in TRANSITIONS:
        raise CommandError(f"cannot move {job['status']} to {status}")
    job["status"] = status
    save(job_dir, job)
    return load(job_dir)


def is_assembly(job_dir: Path) -> bool:
    path = Path(job_dir) / "view.json"
    if not path.is_file():
        return False
    try:
        document = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(document, dict) and document.get("kind") == "assembly"


def approve(job_dir: Path, stage: str) -> dict:
    job_dir = Path(job_dir)
    if is_assembly(job_dir):
        raise CommandError(
            "assemblies cannot be approved; they have no model.3mf to slice. Approve a part job instead"
        )
    job = load(job_dir)
    job = _require_bound_check(job_dir, job)
    if stage == "design":
        if job["status"] == "design_approved":
            return job
        return transition(job_dir, "design_approved")
    if stage == "slice":
        gcode = job_dir / "job.gcode.3mf"
        if not gcode.is_file():
            raise CommandError("slice the job before approving the slice")
        from materialize.meta import sha256_file

        digest = sha256_file(gcode)
        qa = job.get("slice_qa") if isinstance(job.get("slice_qa"), dict) else {}
        if qa.get("ok") is not True or qa.get("gcode_sha256") != digest:
            raise CommandError(
                "slice QA did not pass for this gcode hash; slice again before approving"
            )
        if job["status"] == "failed":
            job = transition(job_dir, "slice_approved")
        elif job["status"] != "slice_approved":
            job = transition(job_dir, "slice_approved")
        job["gcode_sha256"] = digest
        save(job_dir, job)
        return load(job_dir)
    raise CommandError("approval stage must be design or slice")


def _require_bound_check(job_dir: Path, job: dict) -> dict:
    """Design and slice approval both require a passing check for this hash.

    `build` records the check. A later edit of the module or the model makes
    that record stale. Approval does not invent a new pass for the new bytes.
    A job whose module file is not on disk (a synthetic test job) has nothing
    to bind and is left alone.
    """
    module = job.get("module")
    path = Path(module) if module else None
    if path is None or not path.is_file():
        return job
    from materialize.qa.run import bound_hash

    digest = bound_hash(path, job_dir)
    recorded = job.get("check") if isinstance(job.get("check"), dict) else {}
    if recorded.get("ok") is True and recorded.get("module_sha256") == digest:
        return job
    if recorded:
        raise CommandError("check is not bound to this module hash; build again before approving")
    from materialize.qa.run import store_check

    fresh = store_check(path, job.get("params") or {}, job_dir)
    job["check"] = fresh
    save(job_dir, job)
    if not fresh["ok"]:
        raise CommandError("check did not pass for this module hash; fix the part and build again")
    return job


def retry(job_dir: Path) -> dict:
    """Return a failed job to slice_approved when the gcode hash is unchanged."""
    job_dir = Path(job_dir)
    job = load(job_dir)
    if job["status"] != "failed":
        raise CommandError(f"retry requires failed, job is {job['status']}")
    return approve(job_dir, "slice")
