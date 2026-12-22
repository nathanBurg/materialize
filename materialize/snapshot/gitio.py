"""Read a commit from git objects.

Blob bytes come from `git cat-file`. That is the object store, so a dirty
worktree or a text-mode checkout cannot change the snapshot.
"""

import subprocess
from pathlib import Path

from materialize.errors import CommandError

# One marker for both hook writers. The init scaffold and `snapshot install-hook`
# may replace each other's script. A hook without this marker, including the
# older init-only wording, is left alone.
HOOK_MARKER = "materialize-snapshot-hook"
_HOOK_MARKERS = (HOOK_MARKER, "materialize-init-snapshot-hook")


def is_materialize_hook(text: str) -> bool:
    return any(marker in text for marker in _HOOK_MARKERS)


def hook_script(*, with_config: bool) -> str:
    """Post-commit script. Python is resolved when the hook runs, not at install time.

    `MATERIALIZE_PYTHON` wins, then the checkout's `.venv`, then a `python3` or
    `python` on `PATH` that can import materialize. `--if-enabled` makes the
    hook a no-op when history storage is turned off. It prints nothing, and the
    commit still succeeds.
    """
    config = ""
    if with_config:
        config = ' --config "$git_dir/materialize-snapshot.json"'
    return f"""#!/bin/sh
# {HOOK_MARKER}
set -eu
repo=$(git rev-parse --show-toplevel)
git_dir=$(git rev-parse --absolute-git-dir)
py=""
if [ -n "${{MATERIALIZE_PYTHON:-}}" ] && [ -x "$MATERIALIZE_PYTHON" ]; then
  py="$MATERIALIZE_PYTHON"
elif [ -x "$repo/.venv/bin/python" ]; then
  py="$repo/.venv/bin/python"
else
  for candidate in python3 python; do
    found=$(command -v "$candidate" 2>/dev/null || true)
    if [ -n "$found" ] && "$found" -c 'import materialize' >/dev/null 2>&1; then
      py="$found"
      break
    fi
  done
fi
if [ -z "$py" ]; then
  echo "materialize snapshot hook: no python can import materialize" >&2
  exit 1
fi
exec "$py" -m materialize snapshot --repo "$repo" --commit HEAD{config} --if-enabled
"""


def git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise CommandError(detail or f"git {' '.join(args)} failed")
    return result.stdout


def toplevel(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").decode().strip())


def git_dir(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--absolute-git-dir").decode().strip())


def hooks_directory(repo: Path) -> Path:
    """core.hooksPath when it is set, otherwise <git-dir>/hooks."""
    try:
        raw = git(repo, "config", "--get", "core.hooksPath").decode().strip()
    except CommandError:
        raw = ""
    if raw:
        path = Path(raw)
        if not path.is_absolute():
            path = (Path(repo) / path).resolve()
        return path
    return git_dir(repo) / "hooks"


def resolve_commit(repo: Path, rev: str) -> str:
    sha = git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()
    if len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha):
        raise CommandError(f"git rev {rev!r} resolved to {sha!r}, not a full sha")
    return sha


def rev_list(repo: Path, rev_range: str) -> list[str]:
    """Commits in `rev_range`, parents before children."""
    raw = git(repo, "rev-list", "--reverse", "--topo-order", rev_range)
    shas = [line.strip() for line in raw.decode().splitlines() if line.strip()]
    for sha in shas:
        if len(sha) != 40:
            raise CommandError(f"unexpected rev-list sha {sha!r}")
    return shas


def tracked_files(repo: Path, sha: str) -> list[dict]:
    """Every blob in the commit tree. `data` is the raw git object."""
    listing = git(repo, "ls-tree", "-r", "-z", sha)
    blobs: list[tuple[str, str]] = []
    for record in listing.split(b"\0"):
        if not record:
            continue
        meta, path_bytes = record.split(b"\t", 1)
        _mode, kind, blob = meta.decode().split(" ", 2)
        if kind != "blob":
            continue
        path = path_bytes.decode("utf-8")
        _safe_path(path)
        blobs.append((path, blob))
    payloads = _cat_blobs(repo, [blob for _path, blob in blobs])
    files = []
    for path, blob in blobs:
        data = payloads[blob]
        files.append({"path": path, "git_blob_sha": blob, "data": data})
    files.sort(key=lambda item: item["path"])
    return files


def commit_fields(repo: Path, sha: str) -> dict:
    marker = b"\x1f"
    fmt = "%H%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cI%x1f%B"
    raw = git(repo, "log", "-1", f"--format={fmt}", sha)
    parts = raw.split(marker, 6)
    if len(parts) != 7:
        raise CommandError(f"could not read commit {sha}")
    commit, parents, name, email, author_date, commit_date, message = parts
    if commit.decode() != sha:
        raise CommandError(f"commit {sha} log returned {commit.decode()}")
    parent_list = [item for item in parents.decode().split() if item]
    name_status, stat = _diff(repo, sha, parent_list)
    branches = [
        line.strip()
        for line in git(repo, "branch", "--contains", sha, "--format=%(refname:short)").decode().splitlines()
        if line.strip()
    ]
    return {
        "sha": sha,
        "parents": parent_list,
        "author_name": name.decode(),
        "author_email": email.decode(),
        "author_date": author_date.decode(),
        "commit_date": commit_date.decode(),
        "message": message.decode(),
        "branches": branches,
        "diff": {"name_status": name_status, **stat},
    }


def _diff(repo: Path, sha: str, parents: list[str]) -> tuple[list[dict], dict]:
    if parents:
        name_raw = git(repo, "diff", "--find-renames", "--name-status", "-z", parents[0], sha)
        stat_raw = git(repo, "diff", "--shortstat", parents[0], sha)
    else:
        name_raw = git(
            repo,
            "diff-tree",
            "-r",
            "--root",
            "--find-renames",
            "--name-status",
            "--no-commit-id",
            "-z",
            sha,
        )
        stat_raw = git(repo, "show", "--format=", "--shortstat", sha)
    return _parse_name_status(name_raw), _parse_shortstat(stat_raw.decode())


def _parse_name_status(raw: bytes) -> list[dict]:
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    rows = []
    index = 0
    while index < len(parts):
        status = parts[index].decode()
        index += 1
        if status[:1] in {"R", "C"}:
            if index + 1 >= len(parts):
                raise CommandError(f"truncated rename record {status}")
            old_path = parts[index].decode()
            new_path = parts[index + 1].decode()
            index += 2
            rows.append({"status": status, "path": new_path, "old_path": old_path})
            continue
        if index >= len(parts):
            raise CommandError(f"truncated name-status record {status}")
        rows.append({"status": status, "path": parts[index].decode()})
        index += 1
    return rows


def _parse_shortstat(text: str) -> dict:
    line = ""
    for candidate in text.splitlines():
        if "changed" in candidate:
            line = candidate.strip()
    if not line:
        return {"files_changed": 0, "insertions": 0, "deletions": 0}
    files = _stat_count(line, "file", " changed")
    if files is None:
        raise CommandError(f"unrecognized diff stat: {line}")
    return {
        "files_changed": files,
        "insertions": _stat_count(line, "insertion", "(+)") or 0,
        "deletions": _stat_count(line, "deletion", "(-)") or 0,
    }


def _stat_count(line: str, noun: str, tail: str) -> int | None:
    import re

    match = re.search(rf"(\d+) {noun}s?{re.escape(tail)}", line)
    if match is None:
        return None
    return int(match.group(1))


def _cat_blobs(repo: Path, shas: list[str]) -> dict[str, bytes]:
    if not shas:
        return {}
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha in shas).encode(),
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise CommandError(detail or "git cat-file --batch failed")
    out = result.stdout
    found: dict[str, bytes] = {}
    cursor = 0
    for sha in shas:
        newline = out.find(b"\n", cursor)
        if newline < 0:
            raise CommandError(f"truncated cat-file response for {sha}")
        header = out[cursor:newline].decode()
        cursor = newline + 1
        if header.endswith(" missing"):
            raise CommandError(f"missing git blob {sha}")
        pieces = header.split(" ")
        if len(pieces) != 3 or pieces[1] != "blob":
            raise CommandError(f"unexpected cat-file header {header!r}")
        size = int(pieces[2])
        data = out[cursor : cursor + size]
        if len(data) != size:
            raise CommandError(f"short git blob {sha}")
        cursor += size
        if cursor >= len(out) or out[cursor : cursor + 1] != b"\n":
            raise CommandError(f"git blob {sha} was not newline-terminated in the batch")
        cursor += 1
        found[sha] = data
    return found


def _safe_path(path: str) -> None:
    if path.startswith("/") or "\\" in path:
        raise CommandError(f"refusing git path {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CommandError(f"refusing git path {path!r}")
