"""Read-only inspection of objects in the configured store."""

import base64
import hashlib
import io
import json
import math
import re
import struct
import zipfile
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict, namedtuple
from collections.abc import Iterator
from itertools import islice
from pathlib import Path, PurePosixPath
from threading import Lock
from time import monotonic
from unicodedata import category
from xml.etree import ElementTree

from materialize.config import redact_credentials
from materialize.errors import CommandError
from materialize.glb import IDENTITY, gltf_matrix_to_cad
from materialize.storage import LocalStore, ObjectStat, OverlayStore, S3Store

_NATIVE_STORES = (LocalStore, S3Store, OverlayStore)

MESH_NAMES = ("model.glb", "model.stl", "model.3mf")
MODEL_NAMES = {*MESH_NAMES, "model.step"}
SLICE_KINDS = {"gcode", "gcode.3mf"}
SIDECARS = ("meta.json", "view.json", "manifest.json", "commit_meta.json", "outcome.json", "job.json", "provenance.json")
CONTENT_TYPES = {
    "glb": "model/gltf-binary", "stl": "model/stl", "3mf": "model/3mf",
    "step": "model/step", "gcode": "text/plain", "gcode.3mf": "application/zip",
    "json": "application/json", "jsonl": "text/plain", "png": "image/png",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
    "txt": "text/plain", "md": "text/plain", "csv": "text/plain",
}


_Scan = namedtuple("_Scan", "objects folders parts owners roots plans hidden modified slices truncated")
_CACHE_SECONDS = 30
_MIN_REFRESH_SECONDS = 5
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class ObjectMissing(CommandError):
    pass


def _key(key: str) -> None:
    if (not key or key.startswith("/") or "\\" in key or ".." in key.split("/")
            or re.match(r"^[a-z][a-z0-9+.-]*:", key.lstrip(), re.I)
            or any(category(char) == "Cc" for char in key)):
        raise CommandError("invalid object key")


def _kind(key: str) -> str:
    name = key.lower()
    if name.endswith(".gcode.3mf"):
        return "gcode.3mf"
    ext = PurePosixPath(name).suffix[1:]
    ext = "step" if ext == "stp" else ext
    return ext if ext in CONTENT_TYPES else "binary"


def content_type(key: str) -> str:
    return CONTENT_TYPES.get(_kind(key), "application/octet-stream")


def _file(stat: ObjectStat) -> dict:
    return {"key": stat.key, "name": stat.key.rsplit("/", 1)[-1], "size": stat.size,
            "etag": stat.etag, "modified": stat.modified, "kind": _kind(stat.key),
            "default_tab": default_tab(stat.key)}


def _folder(key: str) -> dict:
    return {"key": key, "name": key.rstrip("/").rsplit("/", 1)[-1], "kind": "dir",
            "size": None, "etag": None, "modified": None}


def _valid_key(key: str) -> bool:
    try:
        _key(key)
    except CommandError:
        return False
    return True


class StoreBrowser:
    def __init__(self, store, max_bytes: int = 64 * 1024 * 1024, max_segments: int = 400_000,
                 placement_file: Path | None = None, prefixes: dict | None = None,
                 max_objects: int = 60_000):
        self.store = store
        self.max_objects = max_objects
        self.prefixes = {"parts": "parts", "history": "cad/history", **(prefixes or {})}
        self.max_bytes = max_bytes
        self.max_segments = max_segments
        self.placement_file = Path(placement_file) if placement_file else None
        self._cache = {}
        self._cache_lock = Lock()
        self._loading = defaultdict(Lock)
        self._attempts = {}
        self._stale = set()

    def _cached(self, key, load, refresh=False):
        """One loader per key. Other callers get the stale value rather than wait.

        When a load finishes, failed or not, a short quiet period starts: refresh=True and an expired entry
        both reuse the stale value until it ends. A failed reload serves the stale value and marks it stale."""
        with self._cache_lock:
            cached, loader = self._cache.get(key), self._loading[key]

        def quiet():
            with self._cache_lock:
                attempted = self._attempts.get(key)
            return attempted is not None and monotonic() - attempted <= _MIN_REFRESH_SECONDS

        if cached:
            if quiet() or (cached[0] > monotonic() and not refresh):
                return cached[1]
            if not loader.acquire(blocking=False):
                return cached[1]
        else:
            loader.acquire()
        try:
            with self._cache_lock:
                current = self._cache.get(key)
            if current is not cached:
                return current[1]  # another caller finished a load while this one was deciding
            if cached and quiet():
                return cached[1]  # a failed attempt finished in the meantime
            try:
                value = load()
            except Exception:
                with self._cache_lock:
                    self._attempts[key] = monotonic()
                    self._stale.add(key)
                if cached:
                    return cached[1]
                raise
            with self._cache_lock:
                self._cache[key] = (monotonic() + _CACHE_SECONDS, value)
                self._attempts[key] = monotonic()
                self._stale.discard(key)
            return value
        finally:
            loader.release()

    def _scan_roots(self):
        """Prefixes the semantic index reads. A bucket-wide walk would spend its cap on unrelated folders."""
        if not isinstance(self.store, _NATIVE_STORES):
            return [""], False
        history = self.prefixes["history"].strip("/")
        roots = {self.prefixes["parts"].strip("/") + "/", ("history" if history == "cad/history" else history) + "/",
                 history + "/", "plans/"}
        _, namespaces, more = self.store.list_folder("cad/", 500, "")
        roots.update(namespaces)
        return sorted(root for root in roots if not any(root != other and root.startswith(other) for other in roots)), bool(more)

    def _objects(self):
        scan = getattr(self.store, "iter_objects", self.store.list_objects)

        def walk(root):
            rows = (stat for stat in scan(root) if not stat.key.startswith("blobs/") and _valid_key(stat.key))
            return list(islice(rows, self.max_objects + 1))

        roots, more_namespaces = self._scan_roots()
        with ThreadPoolExecutor(min(6, len(roots))) as pool:
            walked = list(pool.map(walk, roots))
        truncated = [root or "bucket" for root, rows in zip(roots, walked) if len(rows) > self.max_objects]
        if more_namespaces:
            truncated.append("cad/ (only the first 500 entries were listed)")
        return [stat for rows in walked for stat in rows[:self.max_objects]], truncated

    def _locate(self, key):
        """Layout, commit, root and track of a revision folder, or None. Prefixes come from settings."""
        segments = key.split("/")
        sha = r"(?:[0-9a-f]{7}|[0-9a-f]{40})"
        parts = self.prefixes["parts"].strip("/").split("/")
        n = len(parts)
        if segments[:n] == parts and len(segments) > n and re.fullmatch(sha, segments[n]):
            return "L3", segments[n], "/".join(segments[:n + 1]), "published"
        history = self.prefixes["history"].strip("/")
        base = ("history" if history == "cad/history" else history).split("/")
        b = len(base)
        if (segments[:b] == base and len(segments) > b + 2 and segments[b + 1] == "snapshots"
                and re.fullmatch(sha, segments[b + 2])):
            return "L2", segments[b + 2], "/".join(segments[:b + 3]), "snapshot"
        if (len(segments) >= 4 and segments[0] == "cad" and "/".join(segments[:2]) != history
                and re.fullmatch(sha, segments[3])):
            return ("L2" if segments[2] == "assembly" else "L1"), segments[3], "/".join(segments[:4]), segments[2]
        return None

    def _directory(self, prefix):
        cursor = ""
        while True:
            page = self.list(prefix, 500, cursor)
            yield from page["dirs"]
            yield from page["files"]
            cursor = page["next_cursor"]
            if not cursor:
                break

    def _raw_json(self, key, limit=2 * 1024 * 1024):
        try:
            if isinstance(self.store, _NATIVE_STORES):
                raw = self.store.read_limited(key, min(limit, self.max_bytes) + 1)
            else:
                raw = self.get(key)
        except CommandError:
            return None
        return None if raw is None or len(raw) > min(limit, self.max_bytes) else raw

    @staticmethod
    def _parse(raw):
        try:
            value = json.loads(raw, parse_constant=_invalid_json_constant, parse_float=_json_float)
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None

    def _document(self, key, limit=2 * 1024 * 1024):
        raw = self._raw_json(key, limit)
        return None if raw is None else self._parse(raw)

    def _scan(self, refresh=False):
        return self._cached("scan", self._build_index, refresh)

    def _searched(self):
        text = f"Bucket index (up to {self.max_objects:,} objects per prefix, excluding blobs/ from results)"
        truncated = self._scan().truncated
        return text + ("; truncated: " + ", ".join(truncated) if truncated else "")

    def _build_index(self):
        rows, truncated = self._objects()
        objects = {stat.key: stat for stat in rows}
        folders = defaultdict(dict)
        for key, stat in objects.items():
            folder, _, name = key.rpartition("/")
            folders[folder][name] = stat
        locations = {folder: location for folder in folders if (location := self._locate(folder))}
        parts = defaultdict(dict)
        owners = {}
        roots = defaultdict(dict)
        root_modified = defaultdict(float)
        plans = defaultdict(list)
        hidden = defaultdict(list)
        slices = {}
        ranks = {}

        def revision(part, location):
            layout, commit, root, track = location
            rev = parts[part].setdefault(commit, {
                "id": commit, "normalized_commit": commit[:7], "commit": commit, "layout": layout, "track": track,
                "models": {}, "slices": [], "sidecars": {}, "newest_modified": 0, "locations": [],
            })
            if not any(row["root"] == root for row in rev["locations"]):
                rev["locations"].append({"layout": layout, "commit": commit, "track": track, "root": root,
                                         "models": {}, "sidecars": {}})
            return rev

        def bind(folder, part, location, files):
            rev = revision(part, location)
            layout, commit, root, track = location
            owners[folder] = (part, location, rev)
            artifacts = next(row for row in rev["locations"] if row["root"] == root)
            modified = max(stat.modified for stat in files.values())
            rev["newest_modified"] = max(modified, rev["newest_modified"])
            rank = (modified, len(commit), layout, folder)
            identity = part, rev["id"]
            if rank > ranks.get(identity, ()):
                ranks[identity] = rank
                rev.update(layout=layout, commit=commit, track=track)
            for name, stat in files.items():
                if name in MODEL_NAMES:
                    field, label = "models", _kind(name)
                elif name in SIDECARS:
                    field, label = "sidecars", name
                else:
                    continue
                artifacts[field].setdefault(label, stat.key)
                field_id = (*identity, field, label)
                field_rank = (bool(files.keys() & MODEL_NAMES), *rank)
                if field_rank > ranks.get(field_id, ()):
                    ranks[field_id] = field_rank
                    rev[field][label] = stat.key
            return rev

        for folder, location in locations.items():
            files = folders[folder]
            layout, commit, root, _ = location
            rel = folder[len(root):].strip("/").split("/")
            if layout == "L2":
                roots[root]
                root_modified[root] = max(root_modified[root], *(stat.modified for stat in files.values()))
                if rel[0] == "plan":
                    plans[root].extend(stat for name, stat in files.items() if name.endswith("expanded.json"))
                hidden[root].extend(_file(stat) for stat in files.values() if _repo_file(stat.key[len(root) + 1:]))
            is_part = ((layout == "L1" and len(rel) == 1 and rel[0])
                       or (layout == "L2" and rel[0] == "projects" and len(rel) >= 2)
                       or (layout == "L3" and len(rel) in {1, 2} and rel[0]))
            if is_part and files.keys() & MODEL_NAMES:
                part = rel[-1]
                roots[root if layout == "L2" else folder.rpartition("/")[0]][part] = folder
                bind(folder, part, location, files)

        for folder, location in locations.items():
            files = folders[folder]
            layout, commit, root, _ = location
            relative = folder[len(root):].strip("/").split("/")
            printed = len(relative) == 3 and relative[0] == "prints"
            published = layout == "L3" and len(relative) == 4 and relative[2] == "slices"
            owner = owners.get(folder)
            if not (printed or published or owner):
                continue
            for name, stat in files.items():
                if _kind(name) not in SLICE_KINDS:
                    continue
                printer = relative[1] if printed or published else ""
                plate = relative[2] if printed and printer == "plates" else None
                part = None if plate else relative[2] if printed else relative[0] if published else owner[0]
                plate_parts = []
                if plate:
                    meta = self._document(files["meta.json"].key) if "meta.json" in files else {}
                    names = (meta or {}).get("parts")
                    if isinstance(names, list):
                        plate_parts = sorted({name for item in names
                                              if isinstance(name := (item.get("id") or item.get("part") or item.get("name")
                                                                     if isinstance(item, dict) else item), str)
                                              and name})
                    if not plate_parts:
                        plate_parts = sorted(name for name, revisions in parts.items()
                                             if commit in revisions
                                             and re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", plate, re.I))
                row = {
                    "key": stat.key, "printer": printer, "kind": "plate" if plate else "part",
                    "plate": plate, "parts": plate_parts, "part": part, "commit": commit,
                    "slice_id": relative[-1] if published else None, "modified": stat.modified,
                    "size": stat.size, "source": "assembly" if printed else "published" if published else "folder",
                }
                slices[stat.key] = row
                if part:
                    rev = owner[2] if owner else bind(folder, part, location, files)
                    rev["slices"].append(row)
                for name in plate_parts:
                    rev = revision(name, location)
                    rev["slices"].append(row)
                    rev["newest_modified"] = max(rev["newest_modified"], stat.modified)
        return _Scan(objects, folders, parts, owners, roots, plans, hidden, root_modified, slices, tuple(truncated))

    def part_index(self):
        return {part: self._sorted_revisions(revisions) for part, revisions in self._scan().parts.items()}

    @staticmethod
    def _sorted_revisions(revisions):
        return sorted(revisions.values(), key=lambda row: (row["newest_modified"], row["commit"]), reverse=True)

    def resolve(self, key):
        _key(key)
        key = key.rstrip("/")
        scan = self._scan()
        owners, slices = scan.owners, scan.slices
        if key not in scan.objects and key not in scan.folders and not any(
            folder.startswith(key + "/") for folder in scan.folders
        ):
            return None
        folder = key
        while folder:
            if folder in owners:
                part, (layout, commit, root, _), revision = owners[folder]
                return {"part": part, "layout": layout, "commit": commit, "root": root, "revision": revision,
                        "default_tab": default_tab(key) if key != folder else "cad"}
            folder = folder.rpartition("/")[0]
        plate = slices.get(key) or next((row for path, row in slices.items()
                                        if row["plate"] and path.rpartition("/")[0] in {key, key.rpartition("/")[0]}),
                                       None)
        if plate and plate["plate"]:
            layout, commit, root, track = self._locate(plate["key"])
            revision = {"commit": commit, "layout": layout, "track": track, "models": {}, "slices": [plate],
                        "sidecars": {}, "normalized_commit": commit[:7], "newest_modified": plate["modified"],
                        "locations": [{"layout": layout, "commit": commit, "track": track, "root": root}]}
            return {"part": None, "plate": plate["plate"], "layout": layout, "commit": commit,
                    "revision": revision, "default_tab": "slice"}
        return None

    def part(self, name, commit="", root=""):
        _key(name)
        if commit and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
            raise CommandError("invalid commit")
        indexed = self._scan().parts.get(name) or self._scan(refresh=True).parts.get(name)
        if not indexed:
            raise ObjectMissing("part not found")
        revisions = self._sorted_revisions(indexed)
        chosen = revisions[0]
        if commit:
            # A full sha matches only itself. A short ref must match exactly one revision.
            # The exact stored root, as resolve() reports it, always names one revision.
            matches = [rev for rev in revisions if rev["commit"] == commit
                       and any(row["root"] == root for row in rev["locations"])] if root else [
                rev for rev in revisions
                if rev["commit"] == commit or (len(commit) < 40 and rev["commit"].startswith(commit))]
            if len(matches) > 1:
                raise ObjectMissing(f"revision {commit} is ambiguous: use a longer sha")
            if not matches:
                raise ObjectMissing("revision not found")
            chosen = matches[0]
        metadata = self._metadata(chosen["sidecars"], chosen["locations"][0]["root"])
        metadata["traceability"].setdefault("git_sha", chosen["commit"])
        job = metadata["sidecars"].get("job.json")
        disagreements = []
        if isinstance(job, dict) and "slice" in job and job["slice"] is None and chosen["slices"]:
            disagreements.append("job.json says not sliced but a slice exists")
        model_revision = chosen
        if not chosen["models"] and chosen["slices"]:
            model_revision = next((rev for rev in revisions if rev["models"]), chosen)
        return {"part": name, "revisions": revisions, "revision": chosen, "metadata": metadata,
                "disagreements": disagreements, "model_commit": model_revision["commit"],
                "model_note": f"Model from commit {model_revision['commit']}" if model_revision is not chosen else "",
                "preview_models": model_revision["models"], "searched": [self._searched()]}

    def home(self, show_repo=False) -> dict:
        scan = self._scan()
        by_prefix, by_sha = self._history(scan)
        groups = defaultdict(list)
        for prefix, parts in scan.roots.items():
            files = scan.folders.get(prefix, {})
            location = self._locate(prefix)
            repo = location and location[0] == "L2"
            has_view = "view.json" in files and any(
                "model.glb" in scan.folders[folder] for folder in parts.values()
            )
            label, _, commit = prefix.rpartition("/")
            revision = _revision(prefix)
            matches = {sha: data for sha, data in by_sha.items() if _related_revision(sha, revision)}
            # A row is joined by its snapshot prefix. Only legacy flat rows fall back to the sha.
            history_fields = by_prefix.get(prefix) or (next(iter(matches.values())) if len(matches) == 1 else {})
            modified = max((stat.modified for stat in files.values()), default=0)
            if repo:
                modified = scan.modified[prefix]
            else:
                modified = max((stat.modified for folder in parts.values() for stat in scan.folders[folder].values()),
                               default=modified)
            groups[label].append({
                **history_fields, "commit": revision if has_view and revision else commit,
                "name": commit if has_view else None, "prefix": prefix, "part_count": len(parts), "parts": sorted(parts),
                "newest_modified": modified, "has_manifest": "manifest.json" in files,
                "has_assembly_view": has_view,
                "kind": "repo snapshot" if repo else "assembly" if has_view else "published" if prefix.startswith("parts/") else "snapshot",
                "repo_file_count": len(scan.hidden.get(prefix, ())),
                "repo_files": scan.hidden.get(prefix, []) if show_repo else [],
                "part_keys": parts,
            })
        result = [{"label": label, "entries": sorted(rows, key=lambda row: row["newest_modified"], reverse=True)}
                  for label, rows in groups.items()]
        return {"groups": sorted(result, key=lambda group: group["entries"][0]["newest_modified"], reverse=True),
                "truncated": list(scan.truncated), "stale": "scan" in self._stale}

    def _history(self, scan):
        """Index rows from every <history>/<repo>/index.json, keyed by snapshot prefix, plus legacy flat rows by sha."""
        base = self.prefixes["history"].strip("/")
        snapshots = "history" if base == "cad/history" else base
        by_prefix, by_sha = {}, {}
        for key in sorted(scan.objects):
            head, _, name = key.rpartition("/")
            if name == "index.json" and (head == base or head.rpartition("/")[0] == base):
                repo = head.rpartition("/")[2] if head != base else None
                for sha, fields, commit_level in _history_rows(self._document(key) or {}):
                    where = [fields["prefix"]] if fields.get("prefix") else (
                        [f"{snapshots}/{repo}/snapshots/{sha}"] if repo else [])
                    if commit_level and repo:
                        # A by_sha row describes the commit wherever it is stored.
                        where += [f"{snapshots}/{repo}/snapshots/{sha}", f"{self.prefixes['parts'].strip('/')}/{sha}"]
                    for prefix in where:
                        by_prefix[prefix] = {**by_prefix.get(prefix, {}), **fields}
                    if not where:
                        by_sha.setdefault(sha, {}).update(fields)
        return by_prefix, by_sha

    def _plan(self, prefix, expect_sha256=None):
        if self.placement_file:
            try:
                with self.placement_file.open("rb") as stream:
                    raw = stream.read(2 * 1024 * 1024 + 1)
                if len(raw) <= 2 * 1024 * 1024:
                    document = json.loads(raw, parse_constant=_invalid_json_constant, parse_float=_json_float)
                    if isinstance(document, dict):
                        return self.placement_file.name, document, None
            except (OSError, ValueError, RecursionError):
                pass

        scan = self._scan()
        location = self._locate(prefix)
        commit = location[1] if location else _revision(prefix)
        roots = sorted(scan.plans, key=lambda root: (
            root == prefix, _related_revision(commit, _revision(root)), scan.modified[root], root,
        ), reverse=True)
        for root in roots:
            plan_commit = self._locate(root)[1]
            fallback = None if _related_revision(commit, plan_commit) else plan_commit
            for stat in sorted(scan.plans[root], key=lambda stat: (stat.modified, stat.key), reverse=True):
                document = self._document(stat.key)
                if document is not None:
                    return stat.key, document, fallback
        # Loose plans/ files. The plan the placement record names wins, then one filed under this commit.
        # Anything else is another plan, and the caller is told which one by its sha.
        candidates = [stat for key, stat in scan.objects.items()
                      if key.startswith("plans/") and key.endswith("expanded.json")][:50]

        def rank(stat):
            plan_commit = _revision(stat.key)
            return bool(plan_commit and _related_revision(commit, plan_commit)), stat.modified, stat.key

        loaded = {}
        for stat in sorted(candidates, key=rank, reverse=True):
            raw = self._raw_json(stat.key)
            document = None if raw is None else self._parse(raw)
            if document is not None:
                loaded[stat.key] = (document, hashlib.sha256(raw).hexdigest())
        if expect_sha256:
            for key, (document, digest) in loaded.items():
                if digest == expect_sha256:
                    return key, document, None
        for stat in sorted((stat for stat in candidates if stat.key in loaded), key=rank, reverse=True):
            document, digest = loaded[stat.key]
            if rank(stat)[0]:
                return stat.key, document, None
            return stat.key, document, _revision(stat.key) or "sha256:" + digest[:12]
        return None, {}, None

    def _bundle(self, prefix, location):
        """A mounted local assembly bundle whose view.json git_sha is the viewed commit."""
        commit = location[1] if location else _revision(prefix)
        for mount in getattr(self.store, "mounts", {}):
            view = self._document(mount + "view.json")
            if view and isinstance(view.get("git_sha"), str) and _same_revision(commit, view["git_sha"]):
                return mount, view
        return None

    def _bundle_assembly(self, prefix, mount, view):
        folders = self._scan().roots.get(prefix, {})
        root = mount.rstrip("/")
        parts = []
        for item in _part_documents(view):
            mesh = item.get("mesh")
            if not isinstance(mesh, str) or not _valid_key(mesh):
                continue
            matrix = item.get("transform")
            matrix = gltf_matrix_to_cad(matrix) if _vector(matrix, 16) else None
            part = item.get("part") if isinstance(item.get("part"), str) else None
            kind = item.get("kind") if item.get("kind") in {"printed", "placeholder"} else "printed"
            color = item.get("color")
            parts.append({
                "id": item["id"], "part_id": item["id"], "name": item.get("name") or item["id"], "instance": None,
                "kind": kind, "color": color if _vector(color, 4) else None,
                "mesh_key": _join(root, mesh), "mesh_kind": PurePosixPath(mesh).suffix.lstrip(".").lower(),
                "part_key": folders.get(part) if part else None, "meta_key": _join(root, mesh),
                "mesh_reason": None,
                "placement": {"matrix": matrix, "source": "assembly bundle", "note": None if matrix else "not placed"},
                "meta": {"git_sha": _revision(prefix), "kind": kind, "part": part},
            })
        parts.sort(key=lambda part: (part["kind"] != "printed", part["id"]))
        unplaced = [part["id"] for part in parts if part["placement"]["matrix"] is None]
        printed = sum(part["kind"] == "printed" for part in parts)
        banner = (f"Full assembly from {mount}view.json: {printed} printed parts and {len(parts) - printed} "
                  f"purchased-part stand-ins, all placed." if not unplaced else
                  f"{len(parts) - len(unplaced)} of {len(parts)} parts placed by {mount}view.json. "
                  f"{len(unplaced)} are in the staging row.")
        return {"prefix": prefix, "parts": parts, "placement": {
            "mode": "partial" if unplaced else "recorded", "source": "assembly bundle", "source_key": mount + "view.json",
            "fallback_commit": None, "convention": "Column-major, Z-up CAD world in mm. Each mesh is already in the assembly frame.",
            "unplaced": unplaced, "banner": banner,
        }}

    def assembly(self, prefix):
        _key(prefix)
        prefix = prefix.rstrip("/")
        location = self._locate(prefix)
        bundle = self._bundle(prefix, location)
        if bundle:
            return self._bundle_assembly(prefix, *bundle)
        if location and location[0] == "L3":
            scan = self._scan()

            def published(scan):
                return [folder for folder, files in scan.folders.items()
                        if folder.rpartition("/")[0] == prefix and "placement.json" in files]

            root = prefix == location[2]
            if (not published(scan)) if root else (
                    prefix not in scan.folders and not any(folder.startswith(prefix + "/") for folder in scan.folders)):
                scan = self._scan(refresh=True)  # a just-published assembly may postdate the cached index
            if root:
                # A published commit root: use its one assembly, if it has exactly one.
                found = published(scan)
                if len(found) > 1:
                    raise CommandError("several assemblies are published at this commit: "
                                       + ", ".join(sorted(folder.rsplit("/", 1)[-1] for folder in found)))
                if found:
                    prefix = found[0]
                    location = self._locate(prefix)
        indexed_commit = location and (location[0] == "L3" or location[0] in {"L1", "L2"} and prefix == location[2])
        if indexed_commit:
            scan = self._scan()
            children = [_file(stat) for stat in scan.folders.get(prefix, {}).values()]
            part_folders = ({folder for folder in scan.folders if folder.rpartition("/")[0] == prefix}
                            if location[0] == "L3" else set(scan.roots.get(prefix, {}).values()))
        else:
            children = list(self._directory(prefix + "/"))
            part_folders = {row["key"].rstrip("/") for row in children if row["kind"] == "dir"}
        view_key = _join(prefix, "view.json")
        placement_key = _join(prefix, "placement.json")
        names = {row["key"] for row in children}
        view = self._document(view_key) if view_key in names else None
        recorded_placement = self._document(placement_key) if placement_key in names else None
        if not isinstance(recorded_placement, dict):
            recorded_placement = None
        stored = {}
        listed = (recorded_placement or {}).get("placements")
        rows = [row for row in listed if isinstance(row, dict) and isinstance(row.get("id"), str)
                and _ID.fullmatch(row["id"])] if isinstance(listed, list) else []
        for row in rows:
            if _vector(row.get("transform"), 16):
                stored[row["id"]] = gltf_matrix_to_cad(row["transform"])
        source_key = fallback_commit = None
        planned = None
        recorded = defaultdict(list)
        for item in _part_documents(view or {}):
            mesh = item.get("mesh")
            if not isinstance(mesh, str) or not _valid_key(mesh):
                continue
            matrix = item.get("transform")
            recorded[_join(prefix, mesh).rpartition("/")[0]].append(
                (item, gltf_matrix_to_cad(matrix) if _vector(matrix, 16) else stored.get(item["id"])))
        matrices = [gltf_matrix_to_cad(row["transform"]) if _vector(row.get("transform"), 16) else _pose_matrix(row)
                    for row in rows]
        backfilled = isinstance((recorded_placement or {}).get("backfill"), dict)
        # Only a backfilled record can be all-identity because positions were lost. A real publish keeps its members.
        flat = backfilled and len(rows) > 1 and all(matrix is None or _near_identity(matrix) for matrix in matrices)
        unmatched = 0
        if flat and not recorded:
            # Every member sits at the origin, which a backfill from a pre-placed bundle produces. The meshes beside
            # the assembly are in their own frames, so that would be a pile. Use the plan layout of the sibling parts.
            commit_root = prefix.rpartition("/")[0]
            part_folders = {folder for folder in scan.folders if folder.rpartition("/")[0] == commit_root
                            and folder != prefix} if indexed_commit else set()
            unmatched = sum(_join(commit_root, row["id"]) not in part_folders for row in rows)
        elif not recorded and rows:
            # placement.json alone lists the members. Their meshes live beside the assembly, in parts/<sha>/<id>/.
            for row, matrix in zip(rows, matrices):
                instance = row.get("instance")
                if not (isinstance(instance, str) and _ID.fullmatch(instance)):
                    instance = None
                recorded[_join(prefix.rpartition("/")[0], row["id"])].append(
                    ({"id": row["id"], "instance": instance, "from_placement": True}, matrix))
        if recorded:
            part_folders = set(recorded)  # view.json lists the assembly's parts, so it is authoritative
        parts = []
        for folder in sorted(part_folders):
            if indexed_commit:
                files = {name: _file(stat) for name, stat in scan.folders.get(folder, {}).items()}
            else:
                files = {row["name"]: row for row in self._directory(folder + "/") if row["kind"] != "dir"}
            job = self._document(_join(folder, "job.json")) if "job.json" in files else None
            provenance = self._document(_join(folder, "provenance.json")) if "provenance.json" in files else None
            job, provenance = job or {}, provenance or {}
            sha = provenance.get("git_sha")
            meta = {"git_sha": sha if isinstance(sha, str) and len(sha) <= 64 else _revision(prefix),
                    "params_count": len(job["params"]) if isinstance(job.get("params"), dict) else 0,
                    "critical_count": len(provenance["critical"]) if isinstance(provenance.get("critical"), list) else 0}
            for item, view_matrix in recorded.get(folder) or [({}, None)]:
                if not files.keys() & MODEL_NAMES and not item:
                    continue
                mesh = next((files[name] for name in MESH_NAMES if name in files), None)
                if item.get("mesh") and not mesh:
                    candidate = files.get(item["mesh"].rsplit("/", 1)[-1])
                    if candidate and candidate["kind"] in {"glb", "stl", "3mf"}:
                        mesh = candidate
                meta_key = mesh["key"] if mesh else files.get("model.step", {}).get("key")
                name = item.get("id") or folder.rsplit("/", 1)[-1]
                from_view = "view.json" if "transform" in item and view_matrix else "placement.json"
                placements = ([(item.get("instance"), view_matrix, from_view)]
                              if view_matrix or item.get("from_placement") else [])
                if not view_matrix and not item.get("from_placement"):
                    if planned is None:
                        expected = ((recorded_placement or {}).get("plan") or {}).get("sha256")
                        source_key, plan, fallback_commit = self._plan(
                            prefix, expected if isinstance(expected, str) else None)
                        planned = {entry["id"]: entry.get("placement") for entry in _part_documents(plan)}
                    placement = planned.get(name)
                    for pose in placement if isinstance(placement, list) else [placement]:
                        if not isinstance(pose, dict):
                            continue
                        instance = pose.get("instance")
                        instance = instance if isinstance(instance, str) and _ID.fullmatch(instance) else None
                        matrix = _pose_matrix(pose)
                        if matrix is not None or instance:
                            placements.append((instance, matrix, "plan"))
                if item.get("from_placement") and not files:
                    folder_key, reason = None, "No mesh published for this member (purchased part or placeholder)"
                else:
                    folder_key, reason = folder, "No GLB, STL or 3MF preview"
                for instance, matrix, source in placements or [(None, None, "none")]:
                    part_id = name + ":" + instance if instance else name
                    parts.append({
                        "id": part_id, "part_id": name, "name": item.get("name", name), "instance": instance,
                        "mesh_key": mesh["key"] if mesh else None, "mesh_kind": mesh["kind"] if mesh else None,
                        "part_key": folder_key, "meta_key": meta_key,
                        "mesh_reason": None if mesh else reason,
                        "placement": {"matrix": matrix, "source": source if matrix else "none",
                                      "note": None if matrix else "not placed"}, "meta": meta,
                    })
        unplaced = [part["id"] for part in parts if part["placement"]["matrix"] is None]
        placed = len(parts) - len(unplaced)
        sources = {part["placement"]["source"] for part in parts} - {"none"}
        source = " + ".join(sorted(sources)) if sources else "none"
        used_keys = [key for name, key in (("view.json", view_key), ("placement.json", placement_key), ("plan", source_key))
                     if name in sources or (name == "plan" and key)]
        used = ", ".join(used_keys) if used_keys else None
        plan = (recorded_placement or {}).get("plan")
        plan = {field: plan[field] for field in ("path", "sha256") if isinstance(plan.get(field), str)
                and len(plan[field]) <= 300} if isinstance(plan, dict) else None
        mode = "none"
        banner = f"Placement is not recorded for this commit. {len(unplaced)} parts are in the staging row."
        if placed and unplaced:
            mode = "partial"
            banner = f"{placed} of {len(parts)} parts have recorded placement ({source}). {len(unplaced)} are in the staging row."
        elif placed:
            mode = "recorded"
            banner = f"Placement from {used}"
        if flat and not recorded:
            note = (f"placement.json holds no usable positions ({len(rows)} rows, {unmatched} of them match no "
                    "published part folder and are ignored). ")
            banner = note + ("The plan layout is used. " if placed else "No plan layout was found. ") + banner
        if fallback_commit:
            label = fallback_commit if fallback_commit.startswith("sha256:") else "commit " + fallback_commit
            banner += f" Placement plan from {label} may differ from the viewed commit."
        return {"prefix": prefix, "parts": parts, "placement": {
            "mode": mode, "source": source, "source_key": used, "plan": plan or None, "fallback_commit": fallback_commit,
            "convention": "Column-major, Z-up CAD world in mm. Plan: T * Rz * Ry * Rx, degrees; "
                          "mesh is in the part's own frame as built by its part.py.",
            "unplaced": unplaced, "banner": banner,
        }}

    def slices_for(self, key):
        _key(key)
        key = key.rstrip("/")
        location = self._locate(key)
        revision = location[1] if location else _revision(key)
        resolved = self.resolve(key)
        part = resolved["part"] if resolved else None
        base = key.rpartition("/")[0] if PurePosixPath(key).suffix else key
        if not resolved and location and location[0] == "L1" and base != location[2]:
            part = base[len(location[2]) + 1:].split("/")[0]
        searched = [self._searched()]
        if base:
            searched.append(base + "/")
        indexed = self._scan().slices
        found = {}
        for row in indexed.values():
            same = _related_revision(row["commit"], revision)
            if (row["key"] == key or row["key"].startswith(key + "/")
                    or (part and (row["part"] == part or part in row["parts"]))
                    or (not part and same and not resolved)):
                found[row["key"]] = {**row, "same_commit": same}
                if row["source"] == "assembly":
                    searched.append(row["key"].rsplit("/", 2)[0] + "/")
        sidecars = resolved["revision"]["sidecars"] if resolved else {}
        job_key = sidecars.get("job.json") or _join(base, "job.json")
        job = self._document(job_key)
        for record in (self._document(sidecars.get("meta.json") or _join(base, "meta.json")), job):
            # The slice recorded by publish may sit outside the capped index.
            value = (record or {}).get("slice")
            slice_key = value.get("key") if isinstance(value, dict) else None
            if (isinstance(slice_key, str) and _valid_key(slice_key) and slice_key not in found
                    and _kind(slice_key) in SLICE_KINDS):
                try:
                    stat = self.head(slice_key)
                except CommandError:
                    continue
                found[slice_key] = {**stat, "printer": value["printer"] if isinstance(value.get("printer"), str) else "",
                                    "slice_id": slice_key.rpartition("/")[0].rpartition("/")[2] or None, "source": "metadata", "commit": revision,
                                    "same_commit": bool(revision), "kind": "part", "plate": None, "part": part}
        if _kind(key) in SLICE_KINDS and key not in found:
            stat = self.head(key)
            found[key] = {**stat, "printer": "", "slice_id": None, "source": "selected", "commit": revision,
                          "same_commit": bool(revision), "kind": "part", "plate": None, "part": part}
        if not location:
            for stat in self._scan().folders.get(base, {}).values():
                if _kind(stat.key) in SLICE_KINDS and stat.key.rpartition("/")[0] == base:
                    found.setdefault(stat.key, {**_file(stat), "printer": "", "slice_id": None, "source": "folder",
                                                "commit": revision, "same_commit": bool(revision), "kind": "part",
                                                "plate": None, "part": part})
        rows = sorted(found.values(), key=lambda row: (
            row["key"] == key, row["same_commit"],
            row["modified"] if not row["same_commit"] and row["source"] == "assembly" else 0,
            "p1s" in row["printer"].lower(), row["modified"],
        ), reverse=True)
        hints = []
        if job is not None:
            value = job.get("slice")
            if isinstance(value, dict):
                hints.append(f"{job_key} slice hint: " + ", ".join(
                    f"{field}={redact_credentials(str(value[field]))}" for field in ("printer", "gcode", "key")
                    if isinstance(value.get(field), str)))
            elif "slice" in job and value is None:
                hints.append("job.json says this part has not been sliced")
        result = {"found": rows, "searched": list(dict.fromkeys(searched)), "part": part, "commit": revision,
                  "note": " ".join(([] if rows else ["No slice found."]) + hints)}
        if not part:
            grouped = defaultdict(list)
            for row in rows:
                if row["part"]:
                    grouped[row["part"]].append(row)
            result["by_part"] = dict(grouped)
        return result

    def list(self, prefix: str = "", limit: int = 100, cursor: str = "", show_repo=None) -> dict:
        if prefix:
            _key(prefix)
            prefix = prefix.rstrip("/") + "/"
        try:
            limit = min(500, max(1, int(limit)))
        except (ValueError, TypeError) as exc:
            raise CommandError("limit must be an integer") from exc
        if isinstance(self.store, _NATIVE_STORES):
            files, dirs, next_cursor = self.store.list_folder(prefix, limit, cursor)
            entries = [_file(item) for item in files if _valid_key(item.key) and item.key != prefix]
            entries.extend(_folder(key) for key in dirs if _valid_key(key))
        else:
            entries_by_key = {}
            for stat in self.store.list_objects(prefix):
                if not stat.key.startswith(prefix) or not _valid_key(stat.key):
                    continue
                name, slash, _ = stat.key[len(prefix):].partition("/")
                if name:
                    child = prefix + name + slash
                    if child > cursor and child not in entries_by_key:
                        entries_by_key[child] = _folder(child) if slash else _file(stat)
            entries = sorted(entries_by_key.values(), key=lambda item: item["key"])
            next_cursor = entries[limit - 1]["key"] if len(entries) > limit else None
            entries = entries[:limit]
        location = self._locate(prefix.rstrip("/"))
        repo_count = 0
        if location and location[0] == "L2":
            root = location[2] + "/"
            if prefix == root:
                if not show_repo:
                    entries = [row for row in entries if not _repo_file(row["key"][len(root):])]
                repo_count = sum(row["key"].startswith(prefix) for row in self._scan().hidden.get(location[2], ()))
        blobs_hidden = not prefix and show_repo is False and any(row["key"] == "blobs/" for row in entries)
        if blobs_hidden:
            entries = [row for row in entries if row["key"] != "blobs/"]
        entries.sort(key=lambda item: item["key"])
        return {"prefix": prefix, "repo_file_count": repo_count, "blobs_hidden": blobs_hidden, "dirs": [row for row in entries if row["kind"] == "dir"],
                "files": [row for row in entries if row["kind"] != "dir"], "next_cursor": next_cursor}

    def head(self, key: str) -> dict:
        _key(key)
        if isinstance(self.store, _NATIVE_STORES):
            stat = self.store.stat(key)
        else:
            stat = next((item for item in self.store.list_objects(key) if item.key == key), None)
        if stat is None:
            raise ObjectMissing("object not found")
        return {**_file(stat), "content_type": content_type(key)}

    def get(self, key: str) -> bytes:
        return self._read(key, self.head(key)["size"])

    def _read(self, key: str, size: int) -> bytes:
        if size > self.max_bytes:
            raise CommandError(f"object exceeds the {self.max_bytes} byte limit")
        if isinstance(self.store, _NATIVE_STORES):
            data = self.store.read_limited(key, self.max_bytes + 1)
        else:
            data = self.store.read(key)
        if data is None:
            raise ObjectMissing("object not found")
        if len(data) > self.max_bytes:
            raise CommandError(f"object exceeds the {self.max_bytes} byte limit")
        return data

    def metadata(self, key: str) -> dict:
        self.head(key)
        folder = key.rpartition("/")[0]
        return self._metadata({name: _join(folder, name) for name in SIDECARS}, folder)

    def _metadata(self, keys, folder=""):
        sidecars = {}
        for name, key in keys.items():
            try:
                raw = self.get(key)
            except ObjectMissing:
                continue
            except CommandError as exc:
                sidecars[name] = {"error": redact_credentials(str(exc))}
                continue
            try:
                sidecars[name] = _redact(json.loads(raw, parse_constant=_invalid_json_constant, parse_float=_json_float))
            except (ValueError, RecursionError):
                sidecars[name] = {"error": "invalid JSON"}
        return {"sidecars": sidecars, "traceability": _redact(_traceability(folder, sidecars))}

    def _mesh_object(self, key):
        if isinstance(self.store, _NATIVE_STORES):
            result = self.store.read_with_stat(key, self.max_bytes + 1)
            if result is None:
                raise ObjectMissing("object not found")
            data, stat = result
            return data, _file(stat)
        before = self.head(key)
        data = self._read(key, before["size"])
        after = self.head(key)
        if any(before[field] != after[field] for field in ("etag", "size")):
            raise CommandError("object changed while loading mesh")
        return data, before

    def mesh_preview(self, key: str) -> tuple[bytes, str, dict]:
        _key(key)
        kind = _kind(key)
        if kind == "step":
            fingerprint = self.head(key)
            try:
                data, _ = self._mesh_object(_join(key.rpartition("/")[0], "model.glb"))
            except ObjectMissing as exc:
                raise ObjectMissing("STEP has no preview here") from exc
            return data, CONTENT_TYPES["glb"], fingerprint
        if kind in {"glb", "stl", "3mf"}:
            data, fingerprint = self._mesh_object(key)
            if kind == "3mf":
                return _convert_3mf(data, self.max_bytes), CONTENT_TYPES["stl"], fingerprint
            return data, CONTENT_TYPES[kind], fingerprint
        raise CommandError("no CAD preview for this object type")

    def mesh(self, key: str) -> tuple[bytes, str]:
        data, mime, _ = self.mesh_preview(key)
        return data, mime

    def slice(self, key: str) -> dict:
        _key(key)
        kind = _kind(key)
        if kind not in {"gcode", "gcode.3mf"}:
            raise CommandError("no slice preview for this object type")
        data = self.get(key)
        preview = _join(key.rpartition("/")[0], "preview.png")
        try:
            self.head(preview)
        except ObjectMissing:
            preview = None
        plate = None
        config = {}
        if kind == "gcode.3mf":
            data, plate, config = _slice_archive(data, self.max_bytes, preview is None)
        result = _parse_gcode(data, self.max_segments)
        bed = config.pop("bed", None)
        if bed and not result.get("bed"):
            result["bed"] = bed
        for name, value in config.items():
            result["totals"].setdefault(name, value)
        result["preview_key"] = preview
        if plate is not None:
            result["preview_png"] = base64.b64encode(plate).decode("ascii")
        return result


def default_tab(key):
    kind = _kind(key)
    return "slice" if kind in SLICE_KINDS else "cad" if kind in {"glb", "stl", "3mf", "step"} else "metadata"


def _repo_file(relative):
    name, _, rest = relative.partition("/")
    return (name.startswith(".") or name in {"docs", "tests", "tools", "config", "pyproject.toml",
                                             "manifest.sha256", "files.json"}
            or (not rest and (name.startswith(("README", "LICENSE")) or name.lower().endswith(".md"))))


def _revision(key):
    segments = key.split("/")
    return next((segment for segment in segments if re.fullmatch(r"[0-9a-f]{7,40}", segment, re.I)), None)


def _same_revision(left, right):
    return bool(left and right and left.lower() == right.lower())


def _related_revision(left, right):
    """Lookup aid: a short legacy folder name may point at a full sha. The part index never merges them."""
    return bool(left and right and (left.lower().startswith(right.lower()) or right.lower().startswith(left.lower())))


def _history_rows(history):
    """(sha, fields, commit_level) for every index row. by_sha rows describe a commit, not one folder."""
    revisions = []
    collections = ((history.get("commits"), False), (history.get("snapshots"), False), (history.get("by_sha"), True))
    for collection, commit_level in collections:
        rows = collection.items() if isinstance(collection, dict) else (
            ((row.get("sha"), row) for row in collection if isinstance(row, dict))
            if isinstance(collection, list) else ()
        )
        for sha, row in rows:
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,40}", sha, re.I) or not isinstance(row, dict):
                continue
            fields = {field: redact_credentials(row[field][:300]) for field in ("branch", "subject", "prefix")
                      if isinstance(row.get(field), str) and row[field]}
            message = row.get("message")
            if isinstance(message, str) and message.strip():
                fields.setdefault("subject", redact_credentials(message.strip().splitlines()[0][:300]))
            branches = [name for name in row["branches"] if isinstance(name, str) and name] if isinstance(
                row.get("branches"), list) else []
            if branches:
                fields.setdefault("branch", redact_credentials(", ".join(branches[:3])[:300]))
            if isinstance(fields.get("prefix"), str):
                fields["prefix"] = fields["prefix"].rstrip("/")
            revisions.append((sha, fields, commit_level))
    return revisions


def _part_documents(document):
    parts = document.get("parts")
    if isinstance(parts, list):
        yield from (part for part in parts if isinstance(part, dict) and isinstance(part.get("id"), str))


def _near_identity(matrix):
    return all(abs(a - b) < 1e-9 for a, b in zip(matrix, IDENTITY))


def _vector(value, size):
    return (isinstance(value, list) and len(value) == size
            and all(type(x) in (int, float) and abs(x) <= 1e100 for x in value))


def _pose_matrix(pose):
    translation = pose.get("translation")
    rotation = pose.get("rotation_deg", [0, 0, 0])
    if not _vector(translation, 3) or not _vector(rotation, 3):
        return None
    rx, ry, rz = (math.radians(value) for value in rotation)
    a, b, c = (math.cos(value) for value in (rx, ry, rz))
    x, y, z = (math.sin(value) for value in (rx, ry, rz))
    return [c*b, z*b, -y, 0,
            c*y*x-z*a, z*y*x+c*a, b*x, 0,
            c*y*a+z*x, z*y*a-c*x, b*a, 0, *translation, 1]


def _invalid_json_constant(value: str):
    raise ValueError(value)


def _json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def _redact(value):
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        return {redact_credentials(key): _redact(item) for key, item in value.items()}
    return value


def _traceability(folder: str, sidecars: dict) -> dict:
    docs = {name: value for name, value in sidecars.items() if isinstance(value, dict)}
    meta = docs.get("meta.json", {})
    manifest = docs.get("manifest.json", {})
    outcome = docs.get("outcome.json", {})
    trace = {field: meta[field] for field in (
        "part", "git_sha", "dirty", "diff_sha256", "params", "files", "gcode_sha256", "printer", "profile_names", "profiles",
        "tools", "bed_type", "slice_id", "approval", "status", "print_status", "run_id",
        "estimated_seconds", "estimated_grams", "printer_model", "warnings", "process_overrides", "bosses",
    ) if field in meta}
    sha = (meta.get("git_sha") or docs.get("view.json", {}).get("git_sha")
           or manifest.get("commit") or docs.get("commit_meta.json", {}).get("sha")
           or docs.get("provenance.json", {}).get("git_sha") or _revision(folder))
    if sha:
        trace["git_sha"] = sha
    if isinstance(manifest.get("files"), list):
        trace.setdefault("files", {
            row["path"]: {"sha256": row.get("sha256"), "bytes": row.get("size"),
                          **({"uploaded": False} if row.get("uploaded") is False else {})}
            for row in manifest["files"] if isinstance(row, dict) and isinstance(row.get("path"), str)
        })
    files = trace.get("files")
    gcode = files.get("job.gcode.3mf", {}) if isinstance(files, dict) else {}
    if isinstance(gcode, dict) and gcode.get("sha256"):
        trace.setdefault("gcode_sha256", gcode["sha256"])
    parent, _, leaf = folder.rpartition("/")
    if parent.endswith("/slices") and leaf:
        trace.setdefault("slice_id", leaf)
    if outcome and "error" not in outcome:
        trace["outcome"] = outcome
        for field in ("run_id", "status"):
            if field in outcome:
                trace[field] = outcome[field]
    return trace


def _zip_read(archive: zipfile.ZipFile, name: str, limit: int) -> bytes:
    if archive.getinfo(name).file_size > limit:
        raise CommandError("archive member exceeds the byte limit")
    with archive.open(name) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise CommandError("archive member exceeds the byte limit")
    return data


def _xml(raw: bytes) -> ElementTree.Element:
    text = raw.decode("utf-8-sig")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("XML declarations are unsupported")
    return ElementTree.fromstring(text)


def _convert_3mf(data: bytes, limit: int) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = _xml(_zip_read(archive, "3D/3dmodel.model", limit))
        return _binary_stl(root, limit)
    except (KeyError, ValueError, OverflowError, struct.error, IndexError, ElementTree.ParseError,
            zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise CommandError("invalid or unsupported 3MF mesh") from exc


def _binary_stl(root: ElementTree.Element, limit: int) -> bytes:
    units = {"micron": .001, "millimeter": 1, "centimeter": 10,
             "meter": 1000, "inch": 25.4, "foot": 304.8}
    scale = units[root.get("unit", "millimeter")]
    meshes = {}
    for obj in root.findall("{*}resources/{*}object"):
        vertices = [tuple(float(vertex.attrib[axis]) for axis in "xyz")
                    for vertex in obj.findall("{*}mesh/{*}vertices/{*}vertex")]
        triangles = [tuple(int(tri.attrib[axis]) for axis in ("v1", "v2", "v3"))
                     for tri in obj.findall("{*}mesh/{*}triangles/{*}triangle")]
        if vertices:
            meshes[obj.attrib["id"]] = vertices, triangles
    result = bytearray(84)
    count = 0
    for item in root.findall("{*}build/{*}item"):
        vertices, triangles = meshes[item.attrib["objectid"]]
        matrix = list(map(float, item.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0").split()))
        if len(matrix) != 12 or not all(math.isfinite(x) for x in matrix):
            raise ValueError("invalid transform")
        if len(result) + 50 * len(triangles) > limit:
            raise CommandError("converted STL exceeds the byte limit")
        for triangle in triangles:
            points = []
            for index in triangle:
                if not 0 <= index < len(vertices):
                    raise ValueError("invalid vertex index")
                x, y, z = vertices[index]
                points.extend(scale * (x * matrix[col] + y * matrix[col + 3]
                                       + z * matrix[col + 6] + matrix[col + 9]) for col in range(3))
            if not all(math.isfinite(x) for x in points):
                raise ValueError("invalid vertex")
            result.extend(struct.pack("<12fH", 0, 0, 0, *points, 0))
            count += 1
    if not count:
        raise ValueError("empty mesh")
    struct.pack_into("<I", result, 80, count)
    return bytes(result)

def _slice_archive(data: bytes, limit: int, include_preview: bool) -> tuple[bytes, bytes | None, dict]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            plates = [name for name in names if re.fullmatch(r"Metadata/plate_[0-9]+\.gcode", name)]
            if not plates:
                raise CommandError("archive has no plate G-code")
            plate = min(plates, key=lambda name: int(PurePosixPath(name).stem.removeprefix("plate_")))
            plate_id = PurePosixPath(plate).stem.removeprefix("plate_")
            preview = plate.removesuffix(".gcode") + ".png"
            preview_limit = min(limit, 4 * 1024 * 1024)
            image = _zip_read(archive, preview, preview_limit) if (
                include_preview and preview in names and archive.getinfo(preview).file_size <= preview_limit
            ) else None
            if image and not image.startswith(b"\x89PNG\r\n\x1a\n"):
                image = None
            config = "Metadata/slice_info.config"
            totals = {}
            if config in names:
                try:
                    root = _xml(_zip_read(archive, config, limit))
                    plate_nodes = root.findall(".//{*}plate")
                    if plate_nodes:
                        root = next((node for node in plate_nodes if any(
                            child.get("key") == "index" and child.get("value") == plate_id
                            for child in node.findall("{*}metadata")
                        )), plate_nodes[0])
                    values = {node.get("key"): node.get("value", "") for node in root.iterfind(".//{*}metadata")}
                    for field, keys in {
                        "estimated_seconds": ("prediction", "print_time"),
                        "estimated_grams": ("used_g", "filament_used_g", "weight"),
                    }.items():
                        for key in keys:
                            value = _number(values.get(key, ""))
                            if value is not None:
                                totals[field] = value
                                break
                except (ValueError, ElementTree.ParseError):
                    pass
            settings = "Metadata/project_settings.config"
            if settings in names and archive.getinfo(settings).file_size <= 1024 * 1024:
                try:
                    project = json.loads(_zip_read(archive, settings, 1024 * 1024))
                    area = project.get("printable_area") if isinstance(project, dict) else None
                    if isinstance(area, list) and all(isinstance(point, str) for point in area):
                        totals["bed"] = _bed_bounds(",".join(area))
                except (ValueError, RecursionError):
                    pass
            return _zip_read(archive, plate, limit), image, totals
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise CommandError("invalid or unsupported slice archive") from exc


_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_WORD = re.compile(r"([A-Z])\s*(" + _NUMBER + ")", re.I)
_LAYER = re.compile(rb"^[ \t]*;[ \t]*LAYER_CHANGE\b", re.M | re.I)
_TIME_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _bed_bounds(area):
    points = re.findall(rf"({_NUMBER})\s*[xX]\s*({_NUMBER})", area)
    if 3 <= len(points) <= 100:
        x, y = zip(*(tuple(map(float, point)) for point in points))
        if all(math.isfinite(value) for value in (*x, *y)) and max(x) > min(x) and max(y) > min(y):
            return {"min": [min(x), min(y)], "max": [max(x), max(y)]}
    return None


def _number(value: str) -> float | None:
    match = re.match(_NUMBER, value.strip())
    if match:
        number = float(match[0])
        if math.isfinite(number):
            return number
    return None


def _gcode_total(comment: str, totals: dict) -> None:
    label, sep, value = comment.strip().lower().partition("=")
    if not sep:
        label, sep, value = comment.strip().lower().partition(":")
    if not sep:
        return
    label = label.strip()
    if label in {"estimated printing time (normal mode)", "model printing time",
                 "estimated printing time", "total estimated time", "time"}:
        times = re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])\b", value)
        number = sum(float(amount) * _TIME_UNITS[unit] for amount, unit in times) if times else _number(value)
        if number is not None and math.isfinite(number):
            if label == "total estimated time":
                totals["estimated_seconds"] = number
            else:
                totals.setdefault("estimated_seconds", number)
    field = {"filament used [g]": "estimated_grams", "total filament used [g]": "estimated_grams",
             "filament used [mm]": "filament_mm", "filament used [cm3]": "filament_cm3"}.get(label)
    if field:
        amounts = [_number(amount) for amount in value.split(",")]
        number = sum(amount for amount in amounts if amount is not None)
        if any(amount is not None for amount in amounts) and math.isfinite(number):
            totals[field] = number


Point = tuple[float, float, float]


def _moves(data: bytes, markers: bool, totals: dict | None = None) -> Iterator[
    tuple[int, float | None, Point, Point, bool, str]
]:
    xyz = (0.0, 0.0, 0.0)
    e = 0.0
    absolute_xyz = absolute_e = True
    layer = -1
    layer_z = None
    pending = False
    feature = "Other"
    for raw in io.BytesIO(data):
        code, _, comment = raw.decode("ascii", errors="ignore").partition(";")
        note = comment.strip()
        feature_comment = re.match(r"(?:TYPE|FEATURE)\s*:\s*(.+)", note, re.I)
        if feature_comment:
            feature = feature_comment[1].strip()[:100] or "Other"
        if markers and re.match(r"LAYER_CHANGE\b", note, re.I):
            pending = True
        elif totals is not None and note:
            _gcode_total(note, totals)
        words = _WORD.findall(code)
        if words and words[0][0].upper() == "N":
            words = words[1:]
        if not words:
            continue
        axis, number = words[0]
        command = axis.upper() + number
        if command in {"G90", "G91"}:
            absolute_xyz = command == "G90"
        elif command in {"M82", "M83"}:
            absolute_e = command == "M82"
        elif command in {"G0", "G00", "G1", "G01", "G92"}:
            args = {letter.upper(): float(value) for letter, value in words[1:]}
            if not all(math.isfinite(value) for value in args.values()):
                continue
            if command == "G92":
                e = args.get("E", e)
                xyz = tuple(args.get(axis, value) for axis, value in zip("XYZ", xyz))
                continue
            target = tuple((args[axis] + (0 if absolute_xyz else value)) if axis in args else value
                           for axis, value in zip("XYZ", xyz))
            new_e = args["E"] + (0 if absolute_e else e) if "E" in args else e
            if not all(math.isfinite(value) for value in (*target, new_e)):
                continue
            extrusion = new_e > e + 1e-8 and xyz[:2] != target[:2]
            z = round(target[2], 2)
            if extrusion and (layer_z is None or pending or (not markers and z != layer_z)):
                layer += 1
                layer_z = z
                pending = False
            if xyz != target:
                yield max(0, layer), layer_z, xyz, target, extrusion, feature
            xyz, e = target, new_e


def _parse_gcode(data: bytes, cap: int) -> dict:
    markers = bool(_LAYER.search(data))
    area = re.search(rb"^[ \t]*;[ \t]*(?:printable_area|bed_shape)\s*=\s*([^\r\n]{1,2048})", data, re.M | re.I)
    bed = _bed_bounds(area[1].decode("ascii", errors="ignore")) if area else None
    totals = {}
    layers = []
    counts = []
    layer_features = []
    features = Counter()
    low = [math.inf] * 3
    high = [-math.inf] * 3
    travels = 0
    for index, z, start, end, extrusion, feature in _moves(data, markers, totals):
        if index == len(layers):
            layers.append({"z": z, "types": [], "travel_count": 0})
            counts.append(0)
            layer_features.append(Counter())
        layer = layers[index]
        layer["z"] = z
        if extrusion:
            counts[index] += 1
            features[feature] += 1
            layer_features[index][feature] += 1
            for axis, (a, b) in enumerate(zip(start, end)):
                low[axis] = min(low[axis], a, b)
                high[axis] = max(high[axis], a, b)
        else:
            layer["travel_count"] += 1
            travels += 1
    if not any(counts):
        layers.clear()
    total = sum(counts)
    quotas = []
    cumulative = 0
    for counts_by_type in layer_features:
        quota = {}
        for feature, count in counts_by_type.items():
            quota[feature] = count if total <= cap else ((cumulative + count) * cap // total
                                                        - cumulative * cap // total)
            cumulative += count
        quotas.append(quota)
    seen = defaultdict(int)
    samples = [defaultdict(list) for _ in layers]
    if total:
        for index, _, start, end, extrusion, feature in _moves(data, markers):
            if not extrusion:
                continue
            seen[index, feature] += 1
            ordinal = seen[index, feature]
            count, quota = layer_features[index][feature], quotas[index][feature]
            if ordinal * quota // count > (ordinal - 1) * quota // count:
                samples[index][feature].extend(round(value, 2) for value in (*start, *end))
    previous_z = 0
    for layer, types in zip(layers, samples):
        layer["height"] = round(layer["z"] - previous_z, 2)
        previous_z = layer["z"]
        layer["types"] = [{"type": feature, "segments": points} for feature, points in types.items()]
    return {"bbox": {"min": [round(x, 2) for x in low], "max": [round(x, 2) for x in high]} if total else None,
            "layer_count": len(layers), "layers": layers, "travel_count": travels, "extrusion_count": total, "bed": bed,
            "totals": totals, "truncated": total > cap,
            "types": [{"type": feature, "count": count} for feature, count in features.items()]}
