"""Upload, start, watch, grab camera frames, and write the outcome."""

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from materialize import jobs
from materialize.errors import CommandError
from materialize.gateway_api import Gateway
from materialize.meta import sha256_bytes
from materialize.publish import publish_run


def run(
    job_dir: Path,
    gateway: Gateway,
    timeout: float = 600,
    storage=None,
    runs_root: Path | None = None,
    runs_prefix: str | None = None,
) -> dict:
    job_dir = Path(job_dir)
    job = jobs.load(job_dir)
    if job["status"] != "slice_approved":
        raise CommandError(f"print requires slice_approved, job is {job['status']}")
    gcode_path = job_dir / "job.gcode.3mf"
    if not gcode_path.is_file():
        raise CommandError("job.gcode.3mf is missing")
    remote = gcode_path.name
    gcode = gcode_path.read_bytes()
    approved = job.get("gcode_sha256") or ""
    digest = sha256_bytes(gcode)
    if not approved:
        raise CommandError("slice approval has no gcode hash; approve the slice again")
    if approved != digest:
        raise CommandError("job.gcode.3mf does not match the approved hash; approve the slice again")
    gateway.upload(remote, gcode)
    jobs.transition(job_dir, "queued")
    try:
        gateway.start(remote, "slice_approved", gcode_sha256=digest)
    except CommandError:
        jobs.transition(job_dir, "slice_approved")
        raise
    jobs.transition(job_dir, "printing")
    run_id = _run_id(job["name"])
    root = Path(runs_root) if runs_root else Path(os.environ.get("MATERIALIZE_RUNS", job_dir / "runs"))
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    frames: list[dict] = []
    warnings: list[str] = []
    events = 0
    final = None
    status_path = run_dir / "status.jsonl"
    try:
        with status_path.open("w", encoding="utf-8") as handle:
            _capture_frame(run_dir, frames, warnings, gateway, handle)
            for event in gateway.events(timeout):
                events += 1
                handle.write(json.dumps(event) + "\n")
                handle.flush()
                state = str(event.get("gcode_state", "")).upper()
                if state in {"FINISH", "FAILED"}:
                    final = event
                    break
            if final is None:
                raise CommandError("print ended before FINISH or FAILED")
            _capture_frame(run_dir, frames, warnings, gateway, handle)
    except CommandError:
        if jobs.load(job_dir)["status"] == "printing":
            jobs.transition(job_dir, "failed")
        raise
    state = str(final.get("gcode_state", "")).upper()
    status = "done" if state == "FINISH" else "failed"
    jobs.transition(job_dir, status)
    outcome = {
        "run_id": run_id,
        "job": job["name"],
        "status": status,
        "gcode_state": state,
        "remote_name": remote,
        "events": events,
        "frames": frames,
        "warnings": warnings,
        "finished_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    (run_dir / "outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
    if storage is not None:
        publish_run(storage, run_id, run_dir, runs_prefix)
    return {
        "job": str(job_dir),
        "status": status,
        "run_id": run_id,
        "outcome": str(run_dir / "outcome.json"),
        "frames": len(frames),
        "warnings": warnings,
        "events": events,
        "gcode_state": state,
    }


def _capture_frame(run_dir: Path, frames: list[dict], warnings: list[str], gateway: Gateway, handle) -> None:
    """A missing camera is a warning. The print still runs to FINISH or FAILED."""
    try:
        _save_frame(run_dir, frames, gateway.frame())
    except CommandError as exc:
        note = str(exc)
        warnings.append(note)
        handle.write(json.dumps({"event": "warning", "message": note}) + "\n")
        handle.flush()


def _save_frame(run_dir: Path, frames: list[dict], blob: bytes) -> None:
    if not blob.startswith(b"\xff\xd8"):
        raise CommandError("camera frame is not a JPEG")
    digest = sha256_bytes(blob)
    if frames and frames[-1]["sha256"] == digest:
        return
    rel = f"frames/{len(frames) + 1:04d}.jpg"
    path = run_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    frames.append({"path": rel, "sha256": digest, "bytes": len(blob)})


def _run_id(name: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{name}-{uuid.uuid4().hex[:8]}"
