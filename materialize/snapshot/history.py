"""History index for per-commit snapshots.

Snapshot file keys are immutable. The index is a catalog: an existing entry
is never rewritten with a different prefix. The same commit can be recorded
on more than one track. New commits are appended. `index.json.sha256` is the
sha256 of the index bytes. Each track has an immutable record at
`<prefix>/<repo>/commits/<sha>/<track>.json`. Branches and the pull request
number change when refs move, so they live in the mutable `refs.json`.
"""

import json

from materialize.errors import CommandError
from materialize.meta import sha256_bytes


def snapshot_prefix(history_prefix: str, repo: str) -> str:
    base = "history" if history_prefix == "cad/history" else history_prefix
    return f"{base}/{check_repo_name(repo)}/snapshots"


def update_index(read, write, prefix: str, repo: str, additions: list[dict], refs: list[dict] | None = None, *, preserve_prefix=False) -> dict:
    repo = _segment(repo, "repo")
    prefix = prefix.strip("/")
    base = f"{prefix}/{repo}"
    index_key = f"{base}/index.json"
    sidecar_key = f"{index_key}.sha256"
    current, rows = _load(read, index_key, sidecar_key)
    known = {(row["sha"], str(row.get("track") or "")): row for row in rows}
    added = 0
    for item in additions:
        sha = _segment(str(item["sha"]), "sha")
        track = _segment(str(item["track"]), "track")
        record = {
            "sha": sha,
            "prefix": str(item["prefix"]),
            "track": track,
            "subject": str(item.get("subject") or ""),
            "parents": list(item.get("parents") or []),
        }
        previous = known.get((sha, track))
        if preserve_prefix and previous is not None and previous.get("prefix") != record["prefix"]:
            continue
        _write_commit(read, write, f"{base}/commits/{sha}/{track}.json", record)
        if previous is None:
            rows.append({key: record[key] for key in ("sha", "prefix", "track", "subject", "parents")})
            known[(sha, track)] = rows[-1]
            added += 1
            continue
        if previous.get("prefix") != record["prefix"]:
            raise CommandError(f"history index already records {sha} on {track} with a different prefix")
    if refs:
        _write_refs(read, write, f"{base}/refs.json", refs)
    document = {"repo": repo, "snapshots": rows}
    body = (json.dumps(document, indent=2) + "\n").encode()
    if current == body:
        return {"key": index_key, "updated": False, "added": 0, "count": len(rows)}
    write(index_key, body)
    write(sidecar_key, (sha256_bytes(body) + "\n").encode())
    return {"key": index_key, "updated": True, "added": added, "count": len(rows)}


def _load(read, index_key: str, sidecar_key: str) -> tuple[bytes | None, list]:
    raw = read(index_key)
    if raw is None:
        sidecar = read(sidecar_key)
        if sidecar is not None:
            raise CommandError(f"{sidecar_key} exists without {index_key}")
        return None, []
    sidecar = read(sidecar_key)
    if sidecar is None:
        raise CommandError(f"{index_key} is missing its sha256 sidecar")
    digest = sidecar.decode().strip().split()[0]
    if digest != sha256_bytes(raw):
        raise CommandError(f"{index_key} does not match its sha256 sidecar")
    try:
        document = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CommandError(f"{index_key} is not JSON") from exc
    rows = document.get("snapshots") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        raise CommandError(f"{index_key} snapshots must be a list")
    return raw, [row for row in rows if isinstance(row, dict) and row.get("sha")]


def _write_refs(read, write, key: str, updates: list[dict]) -> None:
    """Replace the mutable ref index. Commit bytes elsewhere stay untouched."""
    raw = read(key)
    document = {"commits": {}}
    if raw:
        try:
            parsed = json.loads(raw.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("commits"), dict):
            document = parsed
    commits = document.setdefault("commits", {})
    for item in updates:
        sha = _segment(str(item["sha"]), "sha")
        commits[sha] = {
            "branches": sorted(str(name) for name in item.get("branches") or []),
            "pull_request": item.get("pull_request"),
        }
    body = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
    if raw != body:
        write(key, body)


def _write_commit(read, write, key: str, record: dict) -> None:
    body = (json.dumps(record, indent=2) + "\n").encode()
    current = read(key)
    if current is None:
        write(key, body, immutable=True)
        return
    if current != body:
        raise CommandError(f"{key} already exists with different bytes; left in place")


def check_repo_name(repo: str) -> str:
    """Reject a history directory name before any snapshot bytes are written."""
    return _segment(repo, "repo")


def _segment(value: str, label: str) -> str:
    text = value.strip()
    if not text or "/" in text or "\\" in text or text in {".", ".."}:
        raise CommandError(f"invalid {label} {value!r}")
    return text
