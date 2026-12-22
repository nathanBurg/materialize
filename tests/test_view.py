"""Viewer catalog, mesh serving, and private presigned URLs."""

import json
import socket
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from materialize.cli import main
from materialize.errors import CommandError
from materialize.glb import IDENTITY, dump_json, write_glb
from materialize.storage import LocalStore, S3Store
from materialize.view import Viewer


class _Vertex:
    def __init__(self, x, y, z):
        self.X = x
        self.Y = y
        self.Z = z


def _triangle(path: Path, z: float = 0.0) -> bytes:
    write_glb(
        path,
        [_Vertex(0, 0, z), _Vertex(2, 0, z), _Vertex(0, 3, z)],
        [(0, 1, 2)],
        "#e08a3c",
        "tri",
    )
    return path.read_bytes()


def _view(name: str, mesh: str = "model.glb", kind: str = "part") -> dict:
    return {
        "format": 1,
        "kind": kind,
        "name": name,
        "git_sha": "abc123def456",
        "params": {},
        "units": "millimeter",
        "up": "Y",
        "parts": [
            {
                "id": name,
                "name": name,
                "mesh": mesh,
                "color": [0.8, 0.4, 0.2, 1],
                "transform": list(IDENTITY),
            }
        ],
    }


def _get(url: str, token: str | None = None) -> bytes:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    with urlopen(request) as response:
        return response.read()


def test_view_token_is_environment_only(monkeypatch, capsys):
    monkeypatch.setenv("MATERIALIZE_VIEW_TOKEN", "sentinel-private-token")
    for args, code in [(["--help"], 0), (["--token", "sentinel-private-token"], 2)]:
        with pytest.raises(SystemExit) as exc:
            main(["view", *args])
        assert exc.value.code == code
        out, err = capsys.readouterr()
        assert "sentinel-private-token" not in out + err


def test_public_bind_requires_a_token():
    with pytest.raises(CommandError, match="MATERIALIZE_VIEW_TOKEN"):
        Viewer([], host="0.0.0.0")


def test_local_job_serves_and_notices_a_rebuild(tmp_path):
    job = tmp_path / "clip"
    job.mkdir()
    glb = _triangle(job / "model.glb")
    (job / "view.json").write_bytes(dump_json(_view("clip")))
    viewer = Viewer([job], host="127.0.0.1", port=0)
    try:
        base = viewer.start()
        page = _get(base)
        assert b"materialize" in page
        assert b"three.module.js" in page
        catalog = json.loads(_get(base + "api/catalog"))
        item = catalog["items"][0]
        assert item["name"] == "clip"
        assert item["git_sha"] == "abc123def456"
        assert item["source"] == "job"
        version = item["parts"][0]["version"]
        manifest = json.loads(_get(base + "api/manifest?item=" + item["id"]))
        assert manifest["parts"][0]["url"].startswith("/mesh?")
        assert _get(base + manifest["parts"][0]["url"].lstrip("/")) == glb
        _triangle(job / "model.glb", z=4)
        catalog = json.loads(_get(base + "api/catalog"))
        assert catalog["items"][0]["parts"][0]["version"] != version
        manifest = json.loads(_get(base + "api/manifest?item=" + item["id"]))
        body = _get(base + manifest["parts"][0]["url"].lstrip("/"))
        assert body != glb
        assert body[:4] == b"glTF"
    finally:
        viewer.stop()


def test_token_and_path_escape(tmp_path):
    job = tmp_path / "clip"
    job.mkdir()
    _triangle(job / "model.glb")
    (job / "view.json").write_bytes(dump_json(_view("clip")))
    secret = tmp_path / "secret.glb"
    secret.write_bytes(b"secret-bytes")
    escaped = tmp_path / "escaped"
    escaped.mkdir()
    (escaped / "view.json").write_bytes(dump_json(_view("nope", mesh="../secret.glb")))
    viewer = Viewer([job, escaped], host="127.0.0.1", port=0, token="sekret")
    try:
        base = viewer.start()
        with pytest.raises(HTTPError) as denied:
            _get(base + "api/catalog")
        assert denied.value.code == 401
        catalog = json.loads(_get(base + "api/catalog?token=sekret"))
        assert {item["name"] for item in catalog["items"]} == {"clip", "nope"}
        page = _get(base, token="sekret")
        assert b"token=" not in page
        assert b"/viewer.js" in page
        script = _get(base + "vendor/three.module.js", token="sekret")
        assert b"REVISION" in script or b"three" in script[:200]
        status, body = _raw("127.0.0.1", viewer.port, "/api/catalog", {"Authorization": "bearer sekret"})
        assert status == 200
        assert b"clip" in body
        status, body = _raw(
            "127.0.0.1",
            viewer.port,
            "/api/catalog",
            {"Authorization": "Bearer caf\u00e9"},
        )
        assert status == 401
        assert b"caf" not in body
        item_id = next(item["id"] for item in catalog["items"] if item["name"] == "nope")
        with pytest.raises(HTTPError) as blocked:
            _get(base + "mesh?item=" + item_id + "&part=nope&token=sekret")
        assert blocked.value.code == 400
        assert b"secret-bytes" not in blocked.value.read()
    finally:
        viewer.stop()


def test_local_store_catalog(tmp_path):
    store = LocalStore(tmp_path / "store")
    glb = _triangle(tmp_path / "model.glb")
    view = _view("clip")
    store.put("parts/abc123/clip/model.glb", glb)
    store.put("parts/abc123/clip/view.json", dump_json(view))
    store.put(
        "parts/abc123/clip/meta.json",
        dump_json({"files": {"model.glb": {"sha256": "ab" * 32, "bytes": len(glb)}}}),
    )
    viewer = Viewer([], store=store, host="127.0.0.1", port=0)
    try:
        base = viewer.start()
        catalog = json.loads(_get(base + "api/catalog"))
        assert catalog["items"][0]["id"] == "parts/abc123/clip"
        assert catalog["items"][0]["source"] == "store"
        assert catalog["items"][0]["parts"][0]["version"] == "ab" * 8
        manifest = json.loads(_get(base + "api/manifest?item=parts/abc123/clip"))
        assert manifest["parts"][0]["url"].startswith("/mesh?")
        assert _get(base + manifest["parts"][0]["url"].lstrip("/")) == glb
    finally:
        viewer.stop()


def test_presigned_get_against_private_bucket(tmp_path, monkeypatch):
    server, port = _moto_server()
    try:
        monkeypatch.setenv("MATERIALIZE_STORAGE", "s3")
        monkeypatch.setenv("S3_BUCKET", "parts")
        monkeypatch.setenv("S3_REGION", "us-east-1")
        monkeypatch.setenv("S3_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("S3_ENDPOINT_URL", f"http://127.0.0.1:{port}")
        store = S3Store.from_env()
        store.client.create_bucket(Bucket="parts")
        glb = _triangle(tmp_path / "model.glb")
        store.put("parts/sha/clip/model.glb", glb)
        store.put("parts/sha/clip/view.json", dump_json(_view("clip")))
        store.put(
            "parts/sha/clip/meta.json",
            dump_json({"files": {"model.glb": {"sha256": "cd" * 32, "bytes": len(glb)}}}),
        )
        viewer = Viewer([], store=store, host="127.0.0.1", port=0, ttl=60)
        proxied = Viewer([], store=store, host="127.0.0.1", port=0, ttl=60, proxy=True)
        try:
            base = viewer.start()
            manifest = json.loads(_get(base + "api/manifest?item=parts/sha/clip"))
            mesh_url = manifest["parts"][0]["url"]
            assert mesh_url.startswith("http")
            assert "X-Amz-Signature" in mesh_url
            assert "AWSAccessKeyId=" not in mesh_url
            assert _get(mesh_url) == glb
            bare = mesh_url.split("?", 1)[0]
            with pytest.raises(HTTPError) as denied:
                _get(bare)
            assert denied.value.code in {401, 403}
            proxy_base = proxied.start()
            proxy_manifest = json.loads(_get(proxy_base + "api/manifest?item=parts/sha/clip"))
            proxy_url = proxy_manifest["parts"][0]["url"]
            assert proxy_url.startswith("/mesh?")
            assert _get(proxy_base + proxy_url.lstrip("/")) == glb
        finally:
            viewer.stop()
            proxied.stop()
    finally:
        server.stop()


def test_wrong_query_token_does_not_set_the_cookie():
    viewer = Viewer([], host="0.0.0.0", port=0, token="s3cr3t-tok")
    try:
        viewer.start()
        port = viewer.port
        status, headers, body = _response("127.0.0.1", port, "/api/catalog?token=wrong")
        assert status == 401
        assert "set-cookie" not in headers
        assert b"s3cr3t-tok" not in body
        status, headers, body = _response("127.0.0.1", port, "/api/catalog")
        assert status == 401
        assert "set-cookie" not in headers
        status, headers, body = _response("127.0.0.1", port, "/api/manifest?item=missing&token=s3cr3t-tok")
        assert status == 400
        assert "set-cookie" not in headers
        assert b"s3cr3t-tok" not in body
        status, headers, body = _response("127.0.0.1", port, "/?token=s3cr3t-tok")
        assert status == 303
        assert headers.get("location") == "/"
        assert "token=" not in headers.get("location", "")
        assert headers.get("set-cookie", "").startswith("materialize_view=s3cr3t-tok;")
        status, _, body = _response(
            "127.0.0.1",
            port,
            "/",
            {"Cookie": "materialize_view=s3cr3t-tok"},
        )
        assert status == 200
        assert b"/viewer.js" in body
        assert b"s3cr3t-tok" not in body
    finally:
        viewer.stop()


def test_absolute_form_foreign_host_is_rejected(tmp_path):
    job = tmp_path / "clip"
    job.mkdir()
    _triangle(job / "model.glb")
    (job / "view.json").write_bytes(dump_json(_view("clip")))
    viewer = Viewer([job], host="127.0.0.1", port=0)
    try:
        viewer.start()
        port = viewer.port
        status, _, body = _response(
            "127.0.0.1",
            port,
            f"http://rebind.attacker.example:{port}/api/catalog",
            {"Host": f"127.0.0.1:{port}"},
        )
        assert status == 403
        assert str(job).encode() not in body
        status, _, body = _response(
            "127.0.0.1",
            port,
            f"http://127.0.0.1:{port}/api/catalog",
            {"Host": f"127.0.0.1:{port}"},
        )
        assert status == 200
        assert b"clip" in body
    finally:
        viewer.stop()


def test_bracketed_ipv6_host_is_loopback(tmp_path):
    job = tmp_path / "clip"
    job.mkdir()
    _triangle(job / "model.glb")
    (job / "view.json").write_bytes(dump_json(_view("clip")))
    viewer = Viewer([job], host="[::1]", port=0)
    assert viewer.host == "::1"
    try:
        base = viewer.start()
        assert base.startswith("http://[::1]:")
        catalog = json.loads(_get(base + "api/catalog"))
        assert catalog["items"][0]["name"] == "clip"
    finally:
        viewer.stop()


def test_ttl_is_capped():
    with pytest.raises(CommandError, match="604800"):
        Viewer([], ttl=604801)
    with pytest.raises(CommandError, match="30"):
        Viewer([], ttl=29)
    viewer = Viewer([], ttl=604800)
    assert viewer.ttl == 604800


def test_ipv6_loopback_serves(tmp_path):
    job = tmp_path / "clip"
    job.mkdir()
    _triangle(job / "model.glb")
    (job / "view.json").write_bytes(dump_json(_view("clip")))
    viewer = Viewer([job], host="::1", port=0)
    try:
        base = viewer.start()
        assert base.startswith("http://[::1]:")
        page = _get(base)
        assert b"materialize" in page
        catalog = json.loads(_get(base + "api/catalog"))
        assert catalog["items"][0]["name"] == "clip"
    finally:
        viewer.stop()


def test_loopback_rejects_a_rebound_host(tmp_path, monkeypatch):
    server, port = _moto_server()
    try:
        monkeypatch.setenv("MATERIALIZE_STORAGE", "s3")
        monkeypatch.setenv("S3_BUCKET", "parts")
        monkeypatch.setenv("S3_REGION", "us-east-1")
        monkeypatch.setenv("S3_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("S3_ENDPOINT_URL", f"http://127.0.0.1:{port}")
        store = S3Store.from_env()
        store.client.create_bucket(Bucket="parts")
        glb = _triangle(tmp_path / "model.glb")
        store.put("parts/abc/stage_clip/model.glb", glb)
        store.put("parts/abc/stage_clip/view.json", dump_json(_view("stage_clip")))
        job = tmp_path / "clip"
        job.mkdir()
        _triangle(job / "model.glb")
        (job / "view.json").write_bytes(dump_json(_view("clip")))
        viewer = Viewer([job], store=store, host="127.0.0.1", port=0)
        try:
            viewer.start()
            bound = viewer.port
            status, body = _raw(
                "127.0.0.1",
                bound,
                "/api/manifest?item=parts/abc/stage_clip",
                {"Host": f"rebind.attacker.example:{bound}"},
            )
            assert status == 403
            assert b"X-Amz-Signature" not in body
            assert b"Signature=" not in body
            assert str(job).encode() not in body
            status, body = _raw(
                "127.0.0.1",
                bound,
                "/api/catalog",
                {"Host": f"127.0.0.1:{bound}", "Origin": "http://rebind.attacker.example"},
            )
            assert status == 403
            assert str(job).encode() not in body
            status, body = _raw(
                "127.0.0.1",
                bound,
                "/api/manifest?item=parts/abc/stage_clip",
                {"Host": f"localhost:{bound}", "Origin": f"http://127.0.0.1:{bound}"},
            )
            assert status == 200
            payload = json.loads(body)
            assert "X-Amz-Signature" in payload["parts"][0]["url"]
            status, _ = _raw(
                "127.0.0.1",
                bound,
                "/api/catalog",
                {"Host": f"[::1]:{bound}"},
            )
            assert status == 200
        finally:
            viewer.stop()
    finally:
        server.stop()


def test_internal_error_hides_the_exception(tmp_path):
    job = tmp_path / "clip"
    job.mkdir()
    _triangle(job / "model.glb")
    (job / "view.json").write_bytes(dump_json(_view("clip")))
    viewer = Viewer([job], host="127.0.0.1", port=0)
    try:
        viewer.start()

        def boom():
            raise RuntimeError("secret-traceback /tmp/hidden")

        viewer.catalog = boom
        status, body = _raw("127.0.0.1", viewer.port, "/api/catalog", {"Host": f"127.0.0.1:{viewer.port}"})
        assert status == 500
        assert body == b'{"ok": false, "error": "internal error"}'
        assert b"secret-traceback" not in body
    finally:
        viewer.stop()


def _raw(host: str, port: int, path: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    status, _, body = _response(host, port, path, headers)
    return status, body


def _response(
    host: str, port: int, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    headers = headers or {}
    lines = [f"GET {path} HTTP/1.1"]
    sent = {key.lower() for key in headers}
    if "host" not in sent:
        lines.append(f"Host: {host}:{port}")
    for key, value in headers.items():
        lines.append(f"{key}: {value}")
    lines.extend(["Connection: close", "", ""])
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall("\r\n".join(lines).encode("latin-1"))
        chunks = []
        while True:
            block = sock.recv(65536)
            if not block:
                break
            chunks.append(block)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    parsed: dict[str, str] = {}
    for line in head.split(b"\r\n")[1:]:
        if b":" not in line:
            continue
        name, value = line.split(b":", 1)
        parsed[name.decode("latin-1").lower()] = value.decode("latin-1").strip()
    return status, parsed, body


def _moto_server():
    from moto.server import ThreadedMotoServer

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port)
    server.start()
    return server, port


def test_disconnected_client_is_quiet(tmp_path, monkeypatch, capsys):
    from threading import Event, Thread

    from materialize.view import _Handler, _Server

    viewer = Viewer([], store=LocalStore(tmp_path))
    entered, closed = Event(), Event()
    errors = []

    def catalog():
        entered.set()
        assert closed.wait(3)
        return {"items": ["x" * 65536]}

    # Connected sockets exercise the request thread without a TCP listener.
    with _Server(("127.0.0.1", 8765), _Handler, bind_and_activate=False) as server:
        server.viewer = viewer
        handle_error = server.handle_error

        def error(request, address):
            errors.append(sys.exc_info()[1])
            handle_error(request, address)

        monkeypatch.setattr(server, "handle_error", error)
        monkeypatch.setattr(viewer, "catalog", catalog)

        def request(path):
            client, peer = socket.socketpair()
            client.settimeout(3)
            thread = Thread(target=server.process_request_thread, args=(peer, ("127.0.0.1", 12345)), daemon=True)
            thread.start()
            client.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:8765\r\nConnection: close\r\n\r\n".encode())
            return client, thread

        client, thread = request("/api/catalog")
        with client:
            assert entered.wait(3)
        closed.set()
        thread.join(3)
        assert not thread.is_alive()
        client, thread = request("/api/annotations/status")
        with client, client.makefile("rb") as response:
            assert response.read().startswith(b"HTTP/1.1 200 OK")
        thread.join(3)
        assert not errors
        assert capsys.readouterr().err == ""
