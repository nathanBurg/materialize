import copy
import io
import json
import shlex
import sys
from email.message import Message
from pathlib import Path
from urllib.parse import urlencode

import pytest

from materialize.annotations import PREFIX, READ_ONLY, AnnotationStore, find_annotation, pending, status_of
from materialize.browse import StoreBrowser
from materialize.config import StorageSettings, load_annotation_settings
from materialize.errors import CommandError
from materialize.storage import LocalStore, S3Store
from materialize.view import Viewer, _Handler

COMMIT = "cad/v0/phase1/e2ad0d0"
PART = COMMIT + "/carriage"
MESH = PART + "/model.stl"


@pytest.fixture(params=["local", "s3"])
def store(request, tmp_path):
    if request.param == "local":
        yield LocalStore(tmp_path)
    else:
        import boto3
        from moto import mock_aws

        with mock_aws():
            client = boto3.client("s3", region_name="us-east-1",
                                  aws_access_key_id="test", aws_secret_access_key="test")
            client.create_bucket(Bucket="annotation-test")
            yield S3Store("annotation-test", client)


def payload(store, scope_kind="object"):
    store.put(MESH, b"mesh")
    obj = StoreBrowser(store).head(MESH)
    return {"version": 1, "note": "Check alignment", "target": {
        "scope_kind": scope_kind, "scope": MESH if scope_kind == "object" else COMMIT,
        "part_key": PART, "part_id": "carriage", "instance": None, "commit": "e2ad0d0",
        "object": {field: obj[field] for field in ("key", "size", "etag")},
    }, "view": {
        "camera": {"position": [5, 8, 10], "target": [0, 0, 0], "up": [0, 0, 1], "fov": 45, "aspect": 1},
        "canvas": {"w": 600, "h": 600}, "stroke": [[.5, .5]], "hits": [None], "surface_loop": [],
    }}


def test_create_only_scope_isolation_and_stale(store):
    annotations = AnnotationStore(store, StoreBrowser(store))
    record = payload(store)
    record["note"] = "x" * 4100
    mesh, mime, fingerprint = StoreBrowser(store).mesh_preview(MESH)
    assert mesh == b"mesh" and mime == "model/stl"
    assert fingerprint["etag"] == record["target"]["object"]["etag"]
    first = annotations.add(record)
    second = annotations.add(record)
    assert len(first["id"]) == 32 and len(first["note"]) == 4000
    assert [row["id"] for row in annotations.list("object", MESH)] == [second["id"], first["id"]]
    assert annotations.list("commit", COMMIT) == []
    commit_note = annotations.add(payload(store, "commit"))
    assert annotations.list("commit", COMMIT)[0]["id"] == commit_note["id"]
    assert annotations.list("commit", "cad/v0/phase1/1111111") == []
    assert all(not row["stale"] for row in annotations.list("object", MESH))
    row = next(iter(store.list_objects(PREFIX)))
    with pytest.raises(Exception) as failure:
        store.put_if_absent(row.key, b"overwrite")
    assert isinstance(failure.value, FileExistsError) or failure.value.response["Error"]["Code"] == "PreconditionFailed"
    assert store.get(row.key) != b"overwrite"
    with pytest.raises(CommandError, match="put_if_absent is only"):
        store.put_if_absent("parts/unsafe", b"unsafe")
    store.put(MESH, b"new!")
    stale = annotations.list("object", MESH)[0]
    assert stale["stale"] and stale["message"] == "the object changed since this note was made"
    with pytest.raises(CommandError, match="object changed"):
        annotations.add(record)


class Handler(_Handler):
    """Exercise actual request dispatch and responses without binding a port."""

    def __init__(self, viewer, method, path, record=None, origin=None, token=None, content_type="application/json",
                 content_length=None, host="127.0.0.1:8765"):
        self.server = type("Server", (), {"viewer": viewer})()
        self.raw_requestline = f"{method} {path} HTTP/1.1\r\n".encode()
        self.rfile = io.BytesIO()
        self.wfile = io.BytesIO()
        self.close_connection = False
        body = json.dumps(record).encode() if record else b""
        headers = Message()
        headers["Host"] = host
        headers["Content-Length"] = str(len(body) if content_length is None else content_length)
        headers["Content-Type"] = content_type
        if origin is not None:
            headers["Origin"] = origin
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        self.rfile = io.BytesIO(headers.as_bytes().replace(b"\n", b"\r\n") + body)
        if self.parse_request():
            getattr(self, "do_" + self.command, lambda: self.send_error(501))()
        response = self.wfile.getvalue()
        head, _, body = response.partition(b"\r\n\r\n")
        self.status = int(head.split()[1])
        self.response = json.loads(body) if b"Content-Type: application/json" in head else body


def test_post_validation_and_only_annotation_write(tmp_path, monkeypatch):
    store = LocalStore(tmp_path)
    record = payload(store)
    viewer = Viewer([], store=store, token="test-token")
    origin = "http://127.0.0.1:8765"
    put_if_absent = store.put_if_absent
    writes = []

    def guard(key, data):
        assert key.startswith(PREFIX)
        assert Path(key).suffix == ".json"
        writes.append(key)
        put_if_absent(key, data)

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected store mutation")

    monkeypatch.setattr(store, "put_if_absent", guard)
    monkeypatch.setattr(store, "put", forbidden)
    monkeypatch.setattr(store, "delete", forbidden)

    def post(body=record, **kwargs):
        return Handler(viewer, "POST", "/api/annotations", body, token="test-token", **kwargs)

    assert post().status == 403
    assert post(origin="http://foreign.test").status == 403
    assert post(origin="http://localhost:8765").status == 403
    assert post(origin=origin, host="attacker:8765").status == 403
    assert post(origin=origin, content_type="text/plain").status == 415
    assert post(origin=origin, content_length=256 * 1024 + 1).status == 413
    assert post({**record, "key": "parts/unsafe"}, origin=origin).status == 400
    wrong_revision = copy.deepcopy(record)
    wrong_revision["target"]["commit"] = "1111111"
    assert post(wrong_revision, origin=origin).status == 400
    assert Handler(viewer, "POST", "/api/store/home", record, origin).status == 405
    assert Handler(viewer, "DELETE", "/api/annotations", record, origin).status == 405
    assert Handler(viewer, "POST", "/api/annotations", record, origin).status == 401
    for route in ("home", "list", f"assembly?prefix={COMMIT}", f"mesh?key={MESH}", f"slices?key={MESH}"):
        assert Handler(viewer, "GET", "/api/store/" + route, token="test-token").status == 200
    assert not writes
    assert post(origin=origin).status == 201
    response = Handler(viewer, "GET", "/api/annotations?scope_kind=object&scope=" + MESH, token="test-token")
    assert response.status == 200 and len(response.response["annotations"]) == len(writes) == 1
    status = Handler(viewer, "GET", "/api/annotations/status", token="test-token")
    assert status.response == {"enabled": True, "writable": True, "bucket_is_separate": False, "prefix": PREFIX,
                               "actor": viewer.actor}

    def denied(*args, **kwargs):
        raise PermissionError("secret backend details")

    monkeypatch.setattr(store, "put_if_absent", denied)
    response = post(origin=origin)
    assert response.status == 403
    assert response.response == {"ok": False, "error": READ_ONLY}



def test_separate_annotation_store_uses_own_credentials_and_writes(tmp_path, monkeypatch):
    settings = StorageSettings(backend="r2", bucket="main", endpoint="https://example.test",
                               region="auto", access_key="read-id", secret_key="read-secret")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MATERIALIZE_ANNOTATIONS_BUCKET", "notes")
    monkeypatch.setenv("MATERIALIZE_ANNOTATIONS_ACCESS_KEY_ID", "write-id")
    monkeypatch.setenv("MATERIALIZE_ANNOTATIONS_SECRET_ACCESS_KEY", "write-secret")
    separate = load_annotation_settings(settings)
    assert (separate.bucket, separate.access_key, separate.secret_key) == ("notes", "write-id", "write-secret")
    assert (separate.endpoint, separate.region) == (settings.endpoint, settings.region)
    assert settings.access_key == "read-id"

    main_store = LocalStore(tmp_path / "main")
    notes_store = LocalStore(tmp_path / "notes")
    viewer = Viewer([], store=main_store, annotation_store=notes_store)
    viewer.annotations.add(payload(main_store))
    assert viewer.annotations.status()["bucket_is_separate"]
    assert not main_store.list_objects(PREFIX)
    assert len(notes_store.list_objects(PREFIX)) == 1


def event_for(record, **fields):
    target = record["target"]
    return {"annotation_id": record["id"], "scope_kind": target["scope_kind"], "scope": target["scope"],
            "type": "fix_requested", "actor": "human:reviewer", **fields}


@pytest.mark.parametrize(("types", "expected"), [
    ([], "open"),
    (["comment", "future"], "open"),
    (["fix_requested", "comment"], "fix_requested"),
    (["fix_requested", "fix_linked", "future"], "fix_linked"),
    (["fix_linked", "resolved"], "resolved"),
    (["resolved", "reopened"], "open"),
    (["resolved", "fix_requested"], "fix_requested"),
])
def test_status(types, expected):
    assert status_of({"type": kind} for kind in types) == expected


def test_append_and_poll_events(store, monkeypatch):
    annotations = AnnotationStore(store, StoreBrowser(store))
    saved = annotations.add(payload(store))
    request = event_for(saved, id="client ID", created="client time", note="Please check",
                        links=[{"kind": "model", "key": MESH}, {"kind": "pr", "url": "https://example.test/pull/1"}])
    for invalid in ({"type": "future"}, {"extra": "field"}, {"actor": "bad\nactor"}, {"actor": ""},
                    {"note": "x" * 4001}, {"links": [{}] * 11}, {"scope": PART},
                    {"links": [{"kind": "url", "url": "javascript:alert(1)"}]},
                    {"links": [{"kind": "url", "url": "https://example.test", "key": MESH}]},
                    {"links": [{"kind": "model", "key": "../model.stl"}]}):
        with pytest.raises(CommandError):
            annotations.add_event({**request, **invalid})
    first = annotations.add_event(request)
    assert first["id"] != request["id"] and first["created"] != request["created"]
    key = next(row.key for row in store.list_objects(PREFIX) if "/events/" in row.key)
    assert key.endswith(first["id"] + ".json")
    with pytest.raises(Exception) as failure:
        store.put_if_absent(key, b"overwrite")
    assert isinstance(failure.value, FileExistsError) or failure.value.response["Error"]["Code"] == "PreconditionFailed"
    assert json.loads(store.get(key)) == first

    calls = []
    for method in ("list_objects", "read_limited"):
        original = getattr(store, method)

        def counted(key, *args, call=method, fn=original):
            calls.append((call, key))
            return fn(key, *args)

        monkeypatch.setattr(store, method, counted)

    scope = ("object", MESH)
    assert annotations.events(*scope) == [first]
    assert calls == [("list_objects", key.split("events/")[0] + "events/"), ("read_limited", key)]
    calls.clear()
    assert annotations.events(*scope, since=first["created"]) == []
    assert len(calls) == 1 and calls[0][0] == "list_objects"

    second = annotations.add_event(event_for(saved, type="comment", actor="agent:worker"))
    calls.clear()
    assert annotations.events(*scope, since=first["created"]) == [second]
    assert [method for method, _ in calls] == ["list_objects", "read_limited"]
    calls.clear()
    [summary] = annotations.list(*scope)
    assert [method for method, _ in calls] == ["list_objects", "read_limited"]
    assert summary["id"] == saved["id"] and summary["event_count"] == 2
    assert summary["status"] == "fix_requested"
    assert summary["last_event"] == {field: second[field] for field in ("created", "actor", "type")}
    assert find_annotation(store, saved["id"]) == find_annotation(store, saved["id"][:8]) == saved
    assert pending(store)[0]["request"] == first

    def denied(*args):
        raise PermissionError("secret details")

    monkeypatch.setattr(store, "put_if_absent", denied)
    with pytest.raises(CommandError, match=READ_ONLY):
        annotations.add_event(request)
    assert not annotations.status()["writable"]


def test_event_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_ACTOR", "human:viewer")
    store = LocalStore(tmp_path)
    viewer = Viewer([], store=store, token="test-token")
    saved = viewer.annotations.add(payload(store))
    body = event_for(saved, actor={"ignored": True}, id="ignored", created="ignored")
    path = "/api/annotations/events"
    origin = "http://127.0.0.1:8765"

    def post(record=body, **kwargs):
        return Handler(viewer, "POST", path, record, token="test-token", **kwargs)

    assert post().status == 403
    assert post(origin="http://localhost:8765").status == 403
    assert post(origin="https://example.test").status == 403
    assert Handler(viewer, "POST", path, body, origin).status == 401
    assert post({**body, "type": "unknown"}, origin=origin).status == 400
    assert post({**body, "annotation_id": "0" * 32}, origin=origin).status == 400
    assert post({**body, "extra": True}, origin=origin).status == 400
    assert post(origin=origin, content_type="text/plain").status == 415
    assert post(origin=origin, content_length=256 * 1024 + 1).status == 413
    first = post(origin=origin)
    assert first.status == 201 and first.response["actor"] == "human:viewer"
    assert first.response["id"] != "ignored" and first.response["created"] != "ignored"
    linked = post({**body, "type": "fix_linked", "links": [{"kind": "url", "url": "https://example.test"}]},
                  origin=origin)
    assert linked.status == 201
    query = urlencode({"scope_kind": "object", "scope": MESH, "since": first.response["created"]})
    assert Handler(viewer, "GET", path + "?" + query).status == 401
    result = Handler(viewer, "GET", path + "?" + query, token="test-token")
    assert result.response == {"events": [linked.response], "actor": "human:viewer"}
    summary = Handler(viewer, "GET", "/api/annotations?" + query, token="test-token").response["annotations"][0]
    assert summary["status"] == "fix_linked" and summary["event_count"] == 2


@pytest.fixture
def old_annotation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("MATERIALIZE_ANNOTATIONS_BUCKET", "")
    monkeypatch.setenv("MATERIALIZE_TRAJECTORY_LOG", "0")
    monkeypatch.setenv("MATERIALIZE_VIEW_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("MATERIALIZE_ACTOR", "agent:worker")
    store = LocalStore(tmp_path / "store")
    record = payload(store)
    sha = "1c85711" + "0" * 33
    scope = f"cad/v0/assembly/{sha}"
    part = scope + "/coupon_post_clamp"
    record["target"] = {"scope_kind": "commit", "scope": scope, "part_key": part, "part_id": "coupon_post_clamp",
                        "object": {"key": part + "/model.glb", "size": 9, "etag": "old-etag"}, "commit": sha}
    record.update(id="df41795646f54a34aa0580835291be65", created="2026-11-28T06:23:43.167624+00:00")
    # Keep the original filename and the commit-scoped target shape, including its missing instance.
    # Compute the scope hash since the production commit is not part of this fixture.
    from hashlib import sha256

    key = f"{PREFIX}commit/{sha256(scope.encode()).hexdigest()[:32]}/20261128T062343167624Z-{record['id']}.json"
    store.put_if_absent(key, json.dumps(record).encode())
    return store, record, key


def test_find_ambiguous_annotation(old_annotation):
    store, record, key = old_annotation
    other = {**record, "id": record["id"][:8] + "0" * 24}
    store.put_if_absent(key.replace(record["id"], other["id"]), json.dumps(other).encode())
    with pytest.raises(CommandError, match="ambiguous"):
        find_annotation(store, record["id"][:8])
    with pytest.raises(CommandError, match="not found"):
        find_annotation(store, "12345678")
    with pytest.raises(CommandError, match="8 to 32"):
        find_annotation(store, "1234")
    assert find_annotation(store, record["id"]) == record


def test_cli_old_annotation_workflow_and_exec(old_annotation, tmp_path, capsys):
    from materialize.cli import main

    store, record, key = old_annotation
    ident = record["id"][:8]

    def cli(*args, as_json=True, code=0):
        assert main(["annotations", *args, *(["--json"] if as_json else [])]) == code
        output = capsys.readouterr()
        assert not output.err
        return json.loads(output.out) if as_json else output.out

    assert cli("list", "--status", "open")[0]["id"] == record["id"]
    assert "coupon_post_clamp" in cli("list", as_json=False)
    assert cli("pending") == []
    assert cli("pending", as_json=False) == ""
    shown = cli("show", ident)
    assert shown["status"] == "open" and shown["thread"] == []
    assert "stroke" not in shown["view"] and "hits" not in shown["view"]
    assert shown["viewer_url"].startswith("http://127.0.0.1:9999/browse#key=cad%2F")
    assert cli("show", ident, "--full", "--viewer-url", "http://localhost:3333")["view"] == record["view"]
    assert "Scope commit" in cli("show", ident, as_json=False)
    requested = cli("post", ident, "--type", "fix_requested", "--note", "Adjust", "--actor", "human:reviewer")
    assert cli("pending")[0]["request"] == requested
    assert "Requested by human:reviewer" in cli("pending", as_json=False)
    script = tmp_path / "worker.py"
    output = tmp_path / "worker.json"
    script.write_text("import json, os, sys\nfrom pathlib import Path\n"
                      "env = {k: v for k, v in os.environ.items() if k.startswith('MATERIALIZE_ANNOTATION_')}\n"
                      "Path(sys.argv[1]).write_text(json.dumps([env, json.load(sys.stdin)]))\n"
                      "sys.exit(7)\n")
    command = shlex.join([sys.executable, str(script), str(output)])
    executed = cli("pending", "--exec", command, "--timeout", "5", code=1)
    assert executed[0]["exit_code"] == 7
    env, stdin = json.loads(output.read_bytes())
    assert env == {"MATERIALIZE_ANNOTATION_ID": record["id"], "MATERIALIZE_ANNOTATION_NOTE": record["note"],
                   "MATERIALIZE_ANNOTATION_OBJECT_KEY": record["target"]["object"]["key"],
                   "MATERIALIZE_ANNOTATION_COMMIT": record["target"]["commit"],
                   "MATERIALIZE_ANNOTATION_PART": "coupon_post_clamp",
                   "MATERIALIZE_ANNOTATION_URL": shown["viewer_url"]}
    assert stdin["thread"] == [requested]
    assert cli("pending")[0]["thread"] == [requested]
    linked = cli("post", ident, "--type", "fix_linked", "--url", "https://example.test/pull/2",
                 "--link", "model=parts/abcdef0/clamp/model.glb")
    assert linked["actor"] == "agent:worker"
    assert linked["links"] == [{"kind": "pr", "url": "https://example.test/pull/2"},
                               {"kind": "model", "key": "parts/abcdef0/clamp/model.glb"}]
    assert cli("pending") == []
    assert cli("resolve", ident)["type"] == "resolved"
    assert "resolved" in cli("resolve", ident, "--note", "Verified", as_json=False)
    assert cli("show", ident)["status"] == "resolved"
    assert "reopened" in cli("post", ident, "--type", "reopened", as_json=False)
    assert cli("show", ident)["status"] == "open"
    assert json.loads(store.get(key)) == record
    assert cli("show", "12345678", code=1)["error"] == "annotation not found"


def test_event_reader_tolerates_future_fields_and_caps_scope(tmp_path):
    from datetime import datetime, timedelta, timezone

    store = LocalStore(tmp_path)
    annotations = AnnotationStore(store, StoreBrowser(store))
    saved = annotations.add(payload(store))
    prefix = store.list_objects(PREFIX)[0].key.rsplit("/", 1)[0]
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(501):
        stamp = start + timedelta(seconds=index)
        event = event_for(saved, version=1, id=f"{index:032x}", created=stamp.isoformat(),
                          type="fix_requested" if index == 0 else "future", extra={"future": True})
        key = f"{prefix}/events/{saved['id']}/{stamp:%Y%m%dT%H%M%S%fZ}-{event['id']}.json"
        store.put_if_absent(key, json.dumps(event).encode())
    events = annotations.events("object", MESH)
    assert len(events) == 500 and events[0]["id"] == f"{1:032x}"
    assert events[-1]["extra"] == {"future": True}
    events[-1]["extra"]["future"] = False
    assert annotations.events("object", MESH, since=events[-2]["created"])[0]["extra"] == {"future": True}
    [summary] = annotations.list("object", MESH)
    assert summary["status"] == "open" and summary["event_count"] == 500


def test_pending_orders_latest_requests(tmp_path):
    store = LocalStore(tmp_path)
    annotations = AnnotationStore(store, StoreBrowser(store))
    first = annotations.add(payload(store))
    second = annotations.add(payload(store))
    annotations.add_event(event_for(first, note="Original request"))
    second_request = annotations.add_event(event_for(second))
    renewed = annotations.add_event(event_for(first, note="Renewed request"))
    annotations.add_event(event_for(second, type="comment"))
    assert [row["request"] for row in pending(store)] == [second_request, renewed]
