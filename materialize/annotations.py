"""Append-only viewer annotations scoped to exact revisions."""

import json
import re
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from heapq import nlargest
from urllib.parse import urlsplit
from uuid import uuid4

from materialize.browse import ObjectMissing, _key, _revision, _vector
from materialize.errors import CommandError

PREFIX = "annotations/v1/"
EVENT_TYPES = ("fix_requested", "comment", "fix_linked", "resolved", "reopened")
KEY_TIME = r"[0-9]{8}T[0-9]{12}Z"
KEY_ID = r"[0-9a-f]{32}"
ANNOTATION_NAME = re.compile(rf"{KEY_TIME}-(?P<id>{KEY_ID})\.json")
ANNOTATION_KEY = re.compile(rf"{PREFIX}(?:object|commit)/{KEY_ID}/{ANNOTATION_NAME.pattern}")
EVENT_NAME = re.compile(rf"events/(?P<annotation_id>{KEY_ID})/(?P<filename>{ANNOTATION_NAME.pattern})")
MAX_EVENTS = 500
MAX_BODY = 256 * 1024
STALE = "the object changed since this note was made"
READ_ONLY = ("The R2 token is read only. Create an Object Read and Write token for the "
             "annotations bucket, see docs/storage.md.")


class AnnotationDenied(CommandError):
    pass


def _require(valid):
    if not valid:
        raise CommandError("invalid annotation")


def _fields(value, *fields):
    _require(isinstance(value, dict) and value.keys() == set(fields))


def _scope(scope_kind, scope):
    _require(scope_kind in ("object", "commit"))
    _text(scope, 1024)
    _key(scope)
    _require(all(segment not in ("", ".") for segment in scope.split("/")))
    return f"{PREFIX}{scope_kind}/{sha256(scope.encode()).hexdigest()[:32]}/"


def _text(value, limit, nullable=False):
    _require((nullable and value is None) or (isinstance(value, str) and 0 < len(value) <= limit
                                               and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)))


def status_of(events):
    status = "open"
    for event in sorted(events, key=lambda row: (row.get("created", ""), row.get("id", ""))):
        kind = event["type"]
        if kind in ("fix_requested", "fix_linked", "resolved"):
            status = kind
        elif kind == "reopened":
            status = "open"
    return status


def _read_record(store, row):
    if row.size <= MAX_BODY * 2:
        try:
            record = json.loads(store.read_limited(row.key, MAX_BODY * 2 + 1) or b"")
            if isinstance(record, dict) and type(record.get("version")) is int and record["version"] == 1:
                return record
        except (ValueError, RecursionError):
            pass
    return {}


def find_annotation(store, id_or_prefix):
    if not re.fullmatch(r"[0-9a-fA-F]{8,32}", id_or_prefix):
        raise CommandError("annotation ID must be 8 to 32 hexadecimal characters")
    matches = [row for row in store.list_objects(PREFIX)
               if (match := ANNOTATION_KEY.fullmatch(row.key)) and match["id"].startswith(id_or_prefix.lower())]
    if not matches:
        raise CommandError("annotation not found")
    if len(matches) != 1:
        raise CommandError("ambiguous annotation ID prefix")
    record = _read_record(store, matches[0])
    if not record or record.get("id") != ANNOTATION_KEY.fullmatch(matches[0].key)["id"]:
        raise CommandError("invalid stored annotation")
    return record


def _when(value):
    _require(isinstance(value, str))
    try:
        result = datetime.fromisoformat(value)
        _require(result.tzinfo is not None and "T" in value)
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise CommandError("invalid event timestamp") from exc


def _link(link):
    _require(isinstance(link, dict) and link.keys() <= {"kind", "url", "key", "label"}
             and ("url" in link) != ("key" in link)
             and link.get("kind") in ("pr", "commit", "slice", "model", "object", "url"))
    if "label" in link and link["label"] != "":
        _text(link["label"], 200)
    if "key" in link:
        _scope("object", link["key"])
    else:
        url = link["url"]
        _text(url, 2000)
        _require(not any(char.isspace() or not char.isprintable() for char in url) and "\\" not in url)
        try:
            parsed = urlsplit(url)
            _require(parsed.scheme in ("http", "https") and bool(parsed.hostname))
            parsed.port
        except ValueError as exc:
            raise CommandError("invalid event link URL") from exc


class AnnotationStore:
    def __init__(self, store, browser, separate=False):
        self.store = store
        self.browser = browser
        self.separate = separate
        self.writable = "unknown"
        self._event_cache = {}

    def status(self):
        return {"enabled": self.store is not None, "writable": self.writable if self.store is not None else False,
                "bucket_is_separate": self.separate, "prefix": PREFIX}

    def add(self, record):
        _fields(record, "version", "note", "target", "view")
        _require(type(record["version"]) is int and record["version"] == 1 and isinstance(record["note"], str))
        note = record["note"][:4000]
        _text(note, 4000)
        target = record["target"]
        _fields(target, "scope_kind", "scope", "part_key", "part_id", "instance", "object", "commit")
        kind, scope = target["scope_kind"], target["scope"]
        prefix = _scope(kind, scope)
        _require(target["commit"] == _revision(scope))
        for field in ("part_key", "part_id", "instance"):
            _text(target[field], 1024, nullable=True)
        part_key = target["part_key"]
        if part_key is not None:
            _scope("object", part_key)
        obj = target["object"]
        _fields(obj, "key", "size", "etag")
        key = obj["key"]
        _scope("object", key)
        _require(type(obj["size"]) is int and obj["size"] >= 0 and isinstance(obj["etag"], str)
                 and len(obj["etag"]) <= 256)
        _require(key == scope if kind == "object" else key.startswith(scope + "/"))
        _require(part_key is None or key.rpartition("/")[0] == part_key)
        _require(_revision(scope) == _revision(key))
        if kind == "commit":
            _require(part_key is not None and (part_key == scope or part_key.startswith(scope + "/")))
        view = record["view"]
        _fields(view, "camera", "canvas", "stroke", "hits", "surface_loop")
        camera = view["camera"]
        _fields(camera, "position", "target", "up", "fov", "aspect")
        _require(all(_vector(camera[field], 3) for field in ("position", "target", "up"))
                 and any(camera["up"]) and camera["position"] != camera["target"]
                 and _vector([camera["fov"], camera["aspect"]], 2)
                 and 0 < camera["fov"] < 180 and 0 < camera["aspect"] <= 1000)
        canvas = view["canvas"]
        _fields(canvas, "w", "h")
        _require(all(type(value) is int and 0 < value <= 32768 for value in canvas.values()))
        stroke, hits = view["stroke"], view["hits"]
        _require(isinstance(stroke, list) and 1 <= len(stroke) <= 400
                 and all(_vector(point, 2) and all(0 <= v <= 1 for v in point) for point in stroke)
                 and isinstance(hits, list) and len(hits) == len(stroke))
        loop = []
        for hit in hits:
            if hit is None:
                continue
            _fields(hit, "p", "part_id", "instance")
            _require(_vector(hit["p"], 3))
            _text(hit["part_id"], 1024, nullable=True)
            _text(hit["instance"], 1024, nullable=True)
            loop.append(hit["p"])
        surface_loop = view["surface_loop"]
        _require(isinstance(surface_loop, list) and len(surface_loop) == len(loop)
                 and all(_vector(point, 3) for point in surface_loop) and surface_loop == loop)
        if self._stale(obj):
            raise CommandError(STALE)
        now = datetime.now(timezone.utc)
        result = {**record, "id": uuid4().hex, "created": now.isoformat(timespec="microseconds"), "note": note}
        storage_key = f"{prefix}{now:%Y%m%dT%H%M%S%fZ}-{result['id']}.json"
        self._write(storage_key, result)
        return result

    def _write(self, storage_key, record):
        try:
            self.store.put_if_absent(storage_key, json.dumps(record, allow_nan=False).encode())
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if isinstance(exc, PermissionError) or code in {"AccessDenied", "Forbidden", "403"}:
                self.writable = False
                raise AnnotationDenied(READ_ONLY) from exc
            raise
        self.writable = True

    def add_event(self, record, *, actor=None):
        _require(isinstance(record, dict) and record.keys() <= {
            "annotation_id", "scope_kind", "scope", "type", "actor", "note", "links", "id", "created",
        })
        kind, scope = record.get("scope_kind"), record.get("scope")
        prefix = _scope(kind, scope)
        annotation_id = record.get("annotation_id")
        _require(isinstance(annotation_id, str) and re.fullmatch(KEY_ID, annotation_id))
        _require(record.get("type") in EVENT_TYPES)
        actor = record.get("actor") if actor is None else actor
        _text(actor, 200)
        _require(actor.isprintable())
        if "note" in record:
            _require(isinstance(record["note"], str))
            if record["note"]:
                _text(record["note"], 4000)
        if "links" in record:
            links = record["links"]
            _require(isinstance(links, list) and len(links) <= 10)
            for link in links:
                _link(link)
        for row in self.store.list_objects(prefix):
            match = ANNOTATION_NAME.fullmatch(row.key.removeprefix(prefix))
            if match and match["id"] == annotation_id:
                annotation = _read_record(self.store, row)
                target = annotation.get("target", {})
                if (annotation.get("id") == annotation_id and isinstance(target, dict)
                        and target.get("scope_kind") == kind and target.get("scope") == scope):
                    break
        else:
            raise CommandError("annotation not found in this scope")

        now = datetime.now(timezone.utc)
        result = {**record, "actor": actor, "version": 1, "id": uuid4().hex, "created": now.isoformat(timespec="microseconds")}
        key = f"{prefix}events/{annotation_id}/{now:%Y%m%dT%H%M%S%fZ}-{result['id']}.json"
        self._write(key, result)
        return result

    def _events(self, rows, prefix, kind, scope, since=None, annotation_ids=None):
        candidates = ((row, match) for row in rows if row.key.startswith(prefix)
                      and (match := EVENT_NAME.fullmatch(row.key[len(prefix):])))
        newest = nlargest(MAX_EVENTS, candidates, key=lambda item: item[1]["filename"])
        cutoff = since.strftime("%Y%m%dT%H%M%S%fZ") if since is not None else ""
        cache = self._event_cache.setdefault(prefix, {})
        for key in cache.keys() - {row.key for row, _ in newest}:
            cache.pop(key, None)
        events = []
        for row, match in reversed(newest):
            annotation_id = match["annotation_id"]
            timestamp, _, _ = match["filename"].partition("-")
            if timestamp <= cutoff or (annotation_ids is not None and annotation_id not in annotation_ids):
                continue
            event = cache.get(row.key)
            if event is None:
                event = _read_record(self.store, row)
                try:
                    created = _when(event.get("created"))
                    if (event.get("id") != match["id"] or event.get("annotation_id") != annotation_id
                            or event.get("scope_kind") != kind or event.get("scope") != scope
                            or not isinstance(event.get("actor"), str) or not isinstance(event.get("type"), str)
                            or created.strftime("%Y%m%dT%H%M%S%fZ") != timestamp):
                        continue
                except (CommandError, OverflowError):
                    continue
                cache[row.key] = event
            events.append(deepcopy(event))
        return events

    def events(self, scope_kind, scope, since=None):
        prefix = _scope(scope_kind, scope)
        cutoff = _when(since) if since is not None else None
        if self.store is None:
            return []
        return self._events(self.store.list_objects(prefix + "events/"), prefix, scope_kind, scope, cutoff)

    def _stale(self, obj):
        try:
            current = self.browser.head(obj["key"])
        except ObjectMissing:
            return True
        return any(current[field] != obj[field] for field in ("etag", "size"))

    def list(self, scope_kind, scope):
        prefix = _scope(scope_kind, scope)
        if self.store is None:
            return []
        rows = self.store.list_objects(prefix)
        newest = nlargest(200, (row for row in rows if row.key.startswith(prefix)
                               and ANNOTATION_NAME.fullmatch(row.key[len(prefix):])), key=lambda row: row.key)
        records = []
        comparisons = {}
        for row in newest:
            if row.size > MAX_BODY * 2:
                continue
            try:
                record = _read_record(self.store, row)
                target = record["target"]
                if not isinstance(record["id"], str):
                    continue
                if target["scope_kind"] != scope_kind or target["scope"] != scope:
                    continue
                obj = target["object"]
                fingerprint = obj["key"], obj["size"], obj["etag"]
                if fingerprint not in comparisons:
                    comparisons[fingerprint] = self._stale(obj)
                stale = comparisons[fingerprint]
            except (CommandError, ValueError, KeyError, TypeError, RecursionError):
                continue
            records.append({**record, "stale": stale, **({"message": STALE} if stale else {})})
        threads = {}
        ids = {record["id"] for record in records}
        for event in self._events(rows, prefix, scope_kind, scope, annotation_ids=ids):
            threads.setdefault(event["annotation_id"], []).append(event)
        return [{**record, **_summary(threads.get(record["id"], []))} for record in records]


def _summary(thread):
    last = {field: thread[-1][field] for field in ("created", "actor", "type")} if thread else None
    return {"status": status_of(thread), "event_count": len(thread), "last_event": last}


def with_thread(record, events):
    thread = [event for event in events if event["annotation_id"] == record["id"]]
    return {**record, **_summary(thread), "thread": thread}


def all_annotations(store):
    annotations = AnnotationStore(store, None)
    scopes = {}
    for row in store.list_objects(PREFIX):
        if ANNOTATION_KEY.fullmatch(row.key) or "/events/" in row.key:
            scopes.setdefault("/".join(row.key.split("/")[:4]) + "/", []).append(row)
    for prefix, rows in scopes.items():
        records = []
        for row in rows:
            match = ANNOTATION_KEY.fullmatch(row.key)
            if not match:
                continue
            record = _read_record(store, row)
            target = record.get("target")
            if record.get("id") != match["id"] or not isinstance(target, dict):
                continue
            try:
                if _scope(target.get("scope_kind"), target.get("scope")) == prefix:
                    records.append(record)
            except CommandError:
                continue
        if records:
            target = records[0]["target"]
            events = annotations._events(rows, prefix, target["scope_kind"], target["scope"])
            for record in records:
                yield with_thread(record, events)


def pending(store):
    records = []
    for record in all_annotations(store):
        if record["status"] == "fix_requested":
            request = next(event for event in reversed(record["thread"]) if event["type"] == "fix_requested")
            records.append({**record, "request": request})
    return sorted(records, key=lambda record: (record["request"]["created"], record["request"]["id"]))
