"""Build a commit snapshot and upload it without deleting anything."""

import json

from materialize.errors import CommandError
from materialize.meta import sha256_bytes
from materialize.snapshot import gitio
from materialize.snapshot.backend import METADATA_NAMES


DEFAULT_INCLUDES = ("projects/", "plan/", "parts/", "assemblies/")


def snapshot_commits(repo, commits: list[str], tracks: dict[str, str], backend_for, pull_request: int | None, includes=None):
    """Snapshot each commit, in the given order, for each track."""
    results = []
    for sha in commits:
        fields = gitio.commit_fields(repo, sha)
        files = gitio.tracked_files(repo, sha)
        for track, prefix in tracks.items():
            backend = backend_for(track, prefix)
            results.append(_sync(backend, fields, files, track, prefix, pull_request, includes or DEFAULT_INCLUDES))
    return results


def _sync(backend, fields: dict, files: list[dict], track: str, prefix: str, pull_request: int | None, includes) -> dict:
    sha = fields["sha"]
    full_prefix = f"{prefix}/{sha}"
    if not _has_tree(backend, sha, files) and _legacy_match(backend, sha[:7], files):
        files_prefix = f"{prefix}/{sha[:7]}"
        payload = {"commit_meta.json": _meta_bytes(fields, track, prefix, files_prefix)}
        uploaded, skipped = _sync_objects(backend, sha, payload)
        action = "metadata" if uploaded else "skipped"
    else:
        files_prefix = full_prefix
        selected = {
            item["path"] for item in files
            if any(
                p == "." or item["path"] == p or item["path"].startswith(p.rstrip("/") + "/")
                for p in includes
            )
        }
        # Keep the selection recorded by an existing immutable manifest.
        existing = backend.get(sha, "files.json")
        if existing is None:
            existing = backend.get(sha, "manifest.json")
        if existing is not None and _files_json_matches(existing, files):
            document = json.loads(existing)
            rows = document["files"] if isinstance(document, dict) else document
            selected = {row["path"] for row in rows if row.get("uploaded", True)}
        elif existing is None:
            checksum = backend.get(sha, "manifest.sha256")
            if checksum is not None and _manifest_matches(checksum, files):
                selected = {item["path"] for item in files}
        tree = _tree_objects(fields, files, track, prefix, full_prefix, selected)
        uploaded, skipped = _sync_objects(backend, sha, tree)
        action = "uploaded" if uploaded else "skipped"
    return {
        "sha": sha,
        "track": track,
        "prefix": prefix,
        "action": action,
        "uploaded": uploaded,
        "skipped": skipped,
        "key": f"{full_prefix}/",
        "files_prefix": files_prefix,
        "subject": fields["message"].split("\n", 1)[0],
        "parents": list(fields["parents"]),
        "branches": list(fields.get("branches") or []),
        "pull_request": pull_request,
    }


def _has_tree(backend, sha: str, files: list[dict]) -> bool:
    names = set(backend.list_rel(sha))
    if any(name in names for name in ("files.json", "manifest.json", "manifest.sha256")):
        return True
    return any(item["path"] in names for item in files)


def _legacy_match(backend, short: str, files: list[dict]) -> bool:
    raw_files = backend.get(short, "files.json")
    if raw_files is None:
        raw_files = backend.get(short, "manifest.json")
    raw_manifest = backend.get(short, "manifest.sha256")
    matched = False
    if raw_files is not None and _files_json_matches(raw_files, files):
        matched = True
    elif raw_manifest is not None and _manifest_matches(raw_manifest, files):
        matched = True
    if not matched:
        return False
    listed = backend.list_rel(short)
    for item in files:
        if listed.get(item["path"]) != len(item["data"]):
            return False
    return True


def _sync_objects(backend, sha: str, objects: dict[str, bytes]) -> tuple[int, int]:
    plan = []
    for rel, data in objects.items():
        info = backend.head(sha, rel)
        digest = sha256_bytes(data)
        if info is None:
            plan.append((rel, data, "put"))
            continue
        remote = info.sha256
        if remote is None and info.size == len(data):
            body = backend.get(sha, rel)
            remote = sha256_bytes(body) if body is not None else None
        if info.size == len(data) and remote == digest:
            plan.append((rel, data, "skip"))
            continue
        raise CommandError(f"{backend.label(sha, rel)} already exists with different bytes; left in place")
    uploaded = 0
    skipped = 0
    for rel, data, action in plan:
        if action == "put":
            backend.put(sha, rel, data)
            stored = backend.get(sha, rel)
            if stored != data:
                raise CommandError(f"{backend.label(sha, rel)} verify failed after upload")
            uploaded += 1
        else:
            skipped += 1
    _verify_list(backend, sha, objects)
    return uploaded, skipped


def _verify_list(backend, sha: str, objects: dict[str, bytes]) -> None:
    listed = backend.list_rel(sha)
    missing = [rel for rel in objects if rel not in listed]
    mismatched = [rel for rel, data in objects.items() if rel in listed and listed[rel] != len(data)]
    if missing or mismatched:
        raise CommandError(
            f"list-back of {sha} failed; missing={missing or 'none'}; size_mismatch={mismatched or 'none'}"
        )


def _tree_objects(fields, files, track, prefix, files_prefix, selected) -> dict[str, bytes]:
    objects = {item["path"]: item["data"] for item in files if item["path"] in selected}
    collision = set(METADATA_NAMES) & {item["path"] for item in files}
    if collision:
        names = ", ".join(sorted(collision))
        raise CommandError(f"tracked path collides with snapshot metadata: {names}")
    objects["files.json"] = _files_json(fields["sha"], files, selected)
    objects["manifest.json"] = _manifest_json(fields["sha"], files, selected)
    objects["manifest.sha256"] = _manifest(files)
    objects["commit_meta.json"] = _meta_bytes(fields, track, prefix, files_prefix)
    return objects


def _files_json(sha: str, files: list[dict], selected) -> bytes:
    document = {
        "commit": sha,
        "files": [
            {
                "path": item["path"],
                "size": len(item["data"]),
                "sha256": sha256_bytes(item["data"]),
                "git_blob_sha": item["git_blob_sha"],
                **({"uploaded": False} if item["path"] not in selected else {}),
            }
            for item in files
        ],
    }
    return _dump(document)


def _manifest_json(sha: str, files: list[dict], selected) -> bytes:
    document = {
        "commit": sha,
        "files": [
            {
                "path": item["path"], "size": len(item["data"]), "sha256": sha256_bytes(item["data"]),
                **({"uploaded": False} if item["path"] not in selected else {}),
            }
            for item in files
        ],
    }
    return _dump(document)


def _manifest(files: list[dict]) -> bytes:
    lines = [f"{sha256_bytes(item['data'])}  {item['path']}\n" for item in files]
    return "".join(lines).encode()


def _meta_bytes(fields: dict, track: str, prefix: str, files_prefix: str) -> bytes:
    diff = fields["diff"]
    document = {
        "sha": fields["sha"],
        "parents": list(fields["parents"]),
        "author_name": fields["author_name"],
        "author_email": fields["author_email"],
        "author_date": fields["author_date"],
        "commit_date": fields["commit_date"],
        "message": fields["message"],
        "diff": {
            "files_changed": diff["files_changed"],
            "insertions": diff["insertions"],
            "deletions": diff["deletions"],
            "name_status": diff["name_status"],
        },
        "track": track,
        "prefix": prefix,
        "files_prefix": files_prefix,
    }
    return _dump(document)


def _files_json_matches(raw: bytes, files: list[dict]) -> bool:
    try:
        parsed = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    rows = parsed.get("files") if isinstance(parsed, dict) else parsed
    if not isinstance(rows, list):
        return False
    current = {item["path"]: item for item in files}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or "path" not in row or "sha256" not in row:
            return False
        path = row["path"]
        seen.add(path)
        item = current.get(path)
        if item is None or row["sha256"] != sha256_bytes(item["data"]):
            return False
        if "size" in row and row["size"] is not None and row["size"] != len(item["data"]):
            return False
    return seen == set(current)


def _manifest_matches(raw: bytes, files: list[dict]) -> bool:
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        return False
    found = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        digest, separator, path = line.partition("  ")
        if not separator:
            digest, separator, path = line.partition(" ")
        if not separator or len(digest) != 64:
            return False
        found[path] = digest
    current = {item["path"]: sha256_bytes(item["data"]) for item in files}
    return found == current


def _dump(document: dict) -> bytes:
    return (json.dumps(document, indent=2) + "\n").encode()
