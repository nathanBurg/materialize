"""Local viewer for parts and assemblies.

Binds to localhost unless a token is set. Job directories are read from disk.
An S3-compatible store stays private: mesh URLs are short-lived presigned GET
URLs, unless `--proxy` is set and the server streams the bytes itself.
"""

import getpass
import hmac
import json
import mimetypes
import os
import socket
import sys
import threading
import traceback
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from materialize.annotations import MAX_BODY, AnnotationDenied, AnnotationStore
from materialize.browse import ObjectMissing, StoreBrowser, content_type
from materialize.config import redact_credentials
from materialize.errors import CommandError
from materialize.meta import sha256_file

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MIN_TTL = 30
MAX_TTL = 604800
STATIC_ROOT = Path(__file__).resolve().parent / "viewer"
STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/browse": "browse.html",
    "/browse.js": "browse.js",
    "/camera.js": "camera.js",
    "/glb.js": "glb.js",
    "/browse-annotations.js": "browse-annotations.js",
    "/viewer.js": "viewer.js",
    "/vendor/three.module.js": "vendor/three.module.js",
    "/vendor/OrbitControls.js": "vendor/OrbitControls.js",
    "/vendor/TransformControls.js": "vendor/TransformControls.js",
}


class Viewer:
    def __init__(
        self,
        roots: list[Path],
        store=None,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str | None = None,
        ttl: int = 300,
        proxy: bool = False,
        placement: Path | None = None,
        annotation_store=None,
    ):
        self.roots = [Path(path) for path in roots]
        self.store = store
        self.browser = StoreBrowser(store, placement_file=placement, prefixes=_browse_prefixes()) if store is not None else None
        self.annotations = AnnotationStore(annotation_store if annotation_store is not None else store,
                                           self.browser, separate=annotation_store is not None)
        self.actor = os.environ.get("MATERIALIZE_ACTOR")
        if self.actor is None:
            self.actor = "human:" + getpass.getuser()
        self.host = _normalize_bind_host(host)
        self.port = int(port)
        self.token = token or None
        self.ttl = int(ttl)
        self.proxy = bool(proxy)
        self._httpd = None
        self._thread = None
        if self.token and (any(ch.isspace() for ch in self.token) or ";" in self.token):
            raise CommandError("token must be one cookie-safe value")
        if not _loopback(self.host) and not self.token:
            raise CommandError("set MATERIALIZE_VIEW_TOKEN when binding outside localhost")
        if self.ttl < MIN_TTL or self.ttl > MAX_TTL:
            raise CommandError(f"presign lifetime must be between {MIN_TTL} and {MAX_TTL} seconds")

    def bind(self) -> None:
        if self._httpd is not None:
            return
        try:
            httpd = _Server((self.host, self.port), _Handler)
        except OSError as exc:
            raise CommandError(f"cannot bind {self.host}:{self.port}: {exc}") from exc
        httpd.viewer = self
        self._httpd = httpd
        self.port = int(httpd.server_address[1])

    def serve(self) -> None:
        self.bind()
        try:
            self._httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd = self._httpd
            self._httpd = None
            if httpd is not None:
                httpd.server_close()

    def start(self) -> str:
        self.bind()
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        httpd = self._httpd
        if httpd is None:
            return
        self._httpd = None
        httpd.shutdown()
        httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def url(self) -> str:
        host = self.host
        if host == "0.0.0.0":
            host = "127.0.0.1"
        if ":" in host:
            host = "[" + host.strip("[]") + "]"
        return f"http://{host}:{self.port}/"

    def info(self) -> dict:
        storage = ""
        if self.store is not None:
            storage = "s3" if hasattr(self.store, "presign_get") else "local"
        return {
            "url": self.url,
            "browse_url": self.url + "browse",
            "host": self.host,
            "port": self.port,
            "jobs": [str(path) for path in self.roots],
            "storage": storage,
            "presign": self._presign,
            "ttl": self.ttl,
        }

    @property
    def _presign(self) -> bool:
        return bool(self.store is not None and hasattr(self.store, "presign_get") and not self.proxy)

    def catalog(self) -> dict:
        items = [*self._job_items(), *self._store_items()]
        return {"items": items}

    def manifest(self, item_id: str) -> dict:
        document, base = self._open(item_id)
        versions = self._versions(document, base)
        parts = []
        for part in document.get("parts") or []:
            version = versions.get(part.get("id") or "", "missing")
            parts.append(
                {
                    "id": part["id"],
                    "name": part.get("name") or part["id"],
                    "color": part.get("color") or [0.8, 0.5, 0.2, 1],
                    "transform": part.get("transform"),
                    "version": version,
                    "url": self._mesh_url(item_id, base, part, version),
                }
            )
        version = "|".join(f"{part['id']}:{part['version']}" for part in parts)
        return {
            "id": item_id,
            "name": document.get("name") or item_id,
            "kind": document.get("kind") or "part",
            "git_sha": document.get("git_sha") or "",
            "source": "job" if isinstance(base, Path) else "store",
            "version": version,
            "expires_in": self.ttl if self._presign and not isinstance(base, Path) else 0,
            "parts": parts,
        }

    def read_mesh(self, item_id: str, part_id: str) -> bytes:
        document, base = self._open(item_id)
        part = next((item for item in document.get("parts") or [] if item.get("id") == part_id), None)
        if part is None:
            raise CommandError("unknown part")
        mesh = str(part.get("mesh") or "")
        if isinstance(base, Path):
            path = _safe_join(base, mesh)
            if not path.is_file():
                raise CommandError("missing mesh")
            return path.read_bytes()
        data = self.store.read(_join_key(base, mesh))
        if data is None:
            raise CommandError("missing mesh")
        return data

    def static_bytes(self, name: str) -> tuple[bytes, str]:
        rel = STATIC.get(name)
        if rel is None:
            raise CommandError("not found")
        path = (STATIC_ROOT / rel).resolve()
        if not path.is_relative_to(STATIC_ROOT) or not path.is_file():
            raise CommandError("not found")
        kind = mimetypes.guess_type(path.name)[0]
        if path.suffix == ".js":
            kind = "text/javascript"
        elif path.suffix == ".html":
            kind = "text/html"
        return path.read_bytes(), f"{kind or 'application/octet-stream'}; charset=utf-8"

    def authorized(self, handler) -> bool:
        if not self.token:
            return True
        supplied = _supplied_token(handler)
        if not supplied:
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), self.token.encode("utf-8"))

    def forbidden(self, handler) -> bool:
        """Reject a rebound Host, and a foreign Origin on API routes.

        Loopback has no token. A page that rebinds its name onto 127.0.0.1
        would otherwise read the catalog and mint presigned URLs. A public
        bind uses the token instead, and its Host is the name the operator opened.
        """
        if not _loopback(self.host):
            return False
        if not _host_ok(handler.headers.get("Host", ""), self.port):
            return True
        if not _request_target_ok(handler.path, self.port):
            return True
        path = urlparse(handler.path).path
        if path in STATIC:
            return False
        return not _origin_ok(handler.headers.get("Origin", ""), self.port)

    def _job_items(self) -> list[dict]:
        items = []
        for job_dir in discover_jobs(self.roots):
            try:
                document = json.loads((job_dir / "view.json").read_text())
            except (OSError, json.JSONDecodeError):
                continue
            parts = []
            versions = self._versions(document, job_dir)
            for part in document.get("parts") or []:
                parts.append(_summary_part(part, versions.get(part.get("id") or "", "missing")))
            stat = (job_dir / "view.json").stat()
            items.append(
                {
                    "id": "job:" + str(job_dir),
                    "name": document.get("name") or job_dir.name,
                    "kind": document.get("kind") or "part",
                    "source": "job",
                    "git_sha": document.get("git_sha") or "",
                    "version": "|".join(f"{part['id']}:{part['version']}" for part in parts),
                    "published_at": stat.st_mtime,
                    "parts": parts,
                }
            )
        return items

    def _store_items(self) -> list[dict]:
        if self.store is None:
            return []
        try:
            objects = {item.key: item for item in self.store.list_objects(_parts_prefix() + "/")}
        except Exception as exc:
            raise CommandError(f"cannot list store: {exc}") from exc
        items = []
        for key, stat in objects.items():
            if not key.endswith("/view.json"):
                continue
            raw = self.store.read(key)
            if not raw:
                continue
            try:
                document = json.loads(raw)
            except json.JSONDecodeError:
                continue
            item_id = key[: -len("/view.json")]
            meta = _meta_files(self.store, objects, item_id)
            parts = []
            for part in document.get("parts") or []:
                try:
                    version = _object_version(item_id, part, objects, meta)
                except CommandError:
                    version = "missing"
                parts.append(_summary_part(part, version))
            items.append(
                {
                    "id": item_id,
                    "name": document.get("name") or item_id.rsplit("/", 1)[-1],
                    "kind": document.get("kind") or "part",
                    "source": "store",
                    "git_sha": document.get("git_sha") or "",
                    "version": "|".join(f"{part['id']}:{part['version']}" for part in parts),
                    "published_at": stat.modified,
                    "parts": parts,
                }
            )
        return items

    def _open(self, item_id: str):
        if item_id.startswith("job:"):
            path = Path(item_id[4:]).resolve()
            known = {job.resolve() for job in discover_jobs(self.roots)}
            if path not in known:
                raise CommandError("unknown job")
            return json.loads((path / "view.json").read_text()), path
        if self.store is None or not item_id.startswith(_parts_prefix() + "/") or ".." in Path(item_id).parts:
            raise CommandError("unknown item")
        raw = self.store.read(item_id + "/view.json")
        if raw is None:
            raise CommandError("unknown item")
        return json.loads(raw), item_id

    def _versions(self, document: dict, base) -> dict[str, str]:
        parts = document.get("parts") or []
        if isinstance(base, Path):
            return {part.get("id") or "": self._file_version(base, part) for part in parts}
        objects = {item.key: item for item in self.store.list_objects(str(base).rstrip("/") + "/")}
        meta = _meta_files(self.store, objects, str(base))
        return {part.get("id") or "": _object_version(str(base), part, objects, meta) for part in parts}

    def _file_version(self, root: Path, part: dict) -> str:
        try:
            path = _safe_join(root, str(part.get("mesh") or ""))
        except CommandError:
            return "missing"
        if not path.is_file():
            return "missing"
        return sha256_file(path)[:16]

    def _mesh_url(self, item_id: str, base, part: dict, version: str) -> str:
        if not isinstance(base, Path) and self._presign:
            return self.store.presign_get(_join_key(base, str(part.get("mesh") or "")), self.ttl)
        query = urlencode({"item": item_id, "part": part["id"], "v": version})
        return f"/mesh?{query}"


def _browse_prefixes() -> dict:
    from materialize.config import configured_prefix

    try:
        return {name: configured_prefix(name).strip("/") for name in ("parts", "history")}
    except CommandError:
        return {}


def _parts_prefix() -> str:
    from materialize.config import configured_prefix

    return configured_prefix("parts").strip("/")


def discover_jobs(roots: list[Path]) -> list[Path]:
    found = []
    seen = set()
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        root = root.resolve()
        candidates = []
        if (root / "view.json").is_file():
            candidates.append(root)
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if child.is_dir() and (child / "view.json").is_file():
                    candidates.append(child.resolve())
        for path in candidates:
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def open_viewer(paths: list[Path], host: str, port: int, token: str | None, ttl: int, proxy: bool,
                placement: Path | None = None, bundles: list[Path] | None = None) -> Viewer:
    roots = [Path(path) for path in paths]
    if not roots:
        default = Path("jobs")
        if default.is_dir():
            roots.append(default)
    from materialize.config import load_annotation_settings, load_storage_settings
    from materialize.storage import store_from_settings

    settings = load_storage_settings()
    store = store_from_settings(settings)
    if bundles:
        from materialize.storage import OverlayStore

        if store is None:
            raise CommandError("--assembly-bundle needs MATERIALIZE_STORAGE")
        for path in bundles:
            if not (Path(path) / "view.json").is_file():
                raise CommandError(f"no view.json in assembly bundle {path}")
        store = OverlayStore(store, {f"local-bundles/{Path(path).resolve().name}": path for path in bundles})
    separate = load_annotation_settings(settings)
    annotation_store = store_from_settings(separate) if separate else None
    if not roots and store is None:
        raise CommandError("pass a job directory, or set MATERIALIZE_STORAGE")
    for path in roots:
        if not path.exists():
            raise CommandError(f"no such path {path}")
    return Viewer(roots, store=store, host=host, port=port, token=token, ttl=ttl, proxy=proxy,
                  placement=placement, annotation_store=annotation_store)


def _loopback(host: str) -> bool:
    return _normalize_bind_host(host) in LOOPBACK


def _normalize_bind_host(host: str) -> str:
    text = host.strip()
    if len(text) >= 2 and text[0] == "[" and text[-1] == "]":
        text = text[1:-1].strip()
    if text.lower() == "localhost":
        return "localhost"
    return text


def _summary_part(part: dict, version: str) -> dict:
    return {
        "id": part.get("id") or "part",
        "name": part.get("name") or part.get("id") or "part",
        "color": part.get("color") or [0.8, 0.5, 0.2, 1],
        "version": version,
    }


def _object_version(prefix: str, part: dict, objects: dict, meta: dict) -> str:
    mesh = str(part.get("mesh") or "")
    recorded = meta.get(mesh) or {}
    digest = recorded.get("sha256") if isinstance(recorded, dict) else ""
    if digest:
        return str(digest)[:16]
    stat = objects.get(_join_key(prefix, mesh)) if mesh else None
    if stat is None:
        return "missing"
    if stat.etag:
        return stat.etag[:16]
    return f"{stat.size}:{stat.modified}"


def _meta_files(store, objects: dict, item_id: str) -> dict:
    key = f"{item_id}/meta.json"
    if key not in objects:
        return {}
    raw = store.read(key)
    if not raw:
        return {}
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    files = meta.get("files") or {}
    return files if isinstance(files, dict) else {}


def _join_key(prefix: str, mesh: str) -> str:
    _reject_mesh(mesh)
    return f"{prefix.rstrip('/')}/{mesh}"


def _safe_join(root: Path, mesh: str) -> Path:
    _reject_mesh(mesh)
    root = Path(root).resolve()
    path = (root / mesh).resolve()
    if not path.is_relative_to(root):
        raise CommandError("invalid mesh path")
    return path


def _reject_mesh(mesh: str) -> None:
    path = Path(mesh)
    if not mesh or path.is_absolute() or ".." in path.parts:
        raise CommandError("invalid mesh path")


def _supplied_token(handler) -> str:
    header = handler.headers.get("Authorization", "")
    scheme, sep, value = header.partition(" ")
    if sep and scheme.lower() == "bearer":
        return value
    for bit in handler.headers.get("Cookie", "").split(";"):
        name, _, cookie = bit.strip().partition("=")
        if name == "materialize_view" and cookie:
            return cookie
    query = parse_qs(urlparse(handler.path).query)
    return query.get("token", [""])[0]


def _host_ok(value: str, port: int) -> bool:
    parsed = _parse_host(value)
    if parsed is None:
        return False
    host, host_port = parsed
    return host_port == str(port) and host in LOOPBACK


def _request_target_ok(target: str, port: int) -> bool:
    """Origin-form is `/path`. Absolute-form names a host, and that host must be loopback too."""
    netloc = urlparse(target).netloc
    if not netloc:
        return True
    return _host_ok(netloc, port)


def _query_token_matches(handler, expected: str | None) -> bool:
    if not expected:
        return False
    supplied = _query_token(handler)
    if not supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _origin_ok(value: str, port: int) -> bool:
    origin = (value or "").strip()
    if not origin:
        return True
    allowed = {f"http://{host}:{port}" for host in ("127.0.0.1", "localhost")}
    allowed.add(f"http://[::1]:{port}")
    return origin.lower() in {item.lower() for item in allowed}


def _parse_host(value: str) -> tuple[str, str] | None:
    text = (value or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    if text.startswith("["):
        end = text.find("]")
        if end <= 1:
            return None
        host = text[1:end]
        rest = text[end + 1 :]
        if rest == "":
            port = ""
        elif rest.startswith(":") and rest.count(":") == 1:
            port = rest[1:]
        else:
            return None
    elif text.count(":") == 1:
        host, port = text.split(":", 1)
    elif ":" in text:
        return None
    else:
        host, port = text, ""
    if not port.isdigit():
        return None
    if host.lower() == "localhost":
        host = "localhost"
    return host, port


def _ipv6_literal(host: str) -> bool:
    return ":" in host.strip().strip("[]")


DISCONNECTED = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def _quiet_disconnect(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except DISCONNECTED:
            self.close_connection = True
    return wrapped


class _Server(ThreadingHTTPServer):
    def __init__(self, server_address, handler, bind_and_activate=True):
        if _ipv6_literal(server_address[0]):
            self.address_family = socket.AF_INET6
        super().__init__(server_address, handler, bind_and_activate)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], DISCONNECTED):
            print("Unhandled viewer request error", file=sys.stderr)
            traceback.print_tb(sys.exc_info()[2])


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    @_quiet_disconnect
    def do_HEAD(self):
        self.do_GET()

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            self.close_connection = True
            self._bytes(405, b'{"ok": false, "error": "method not allowed"}', "application/json",
                        {"Allow": "GET, HEAD", "Connection": "close"})
            return
        super().send_error(code, message, explain)

    @_quiet_disconnect
    def do_POST(self):
        self.close_connection = True
        if self.path not in ("/api/annotations", "/api/annotations/events"):
            self.send_error(501)
            return
        viewer = self.server.viewer
        origin = self.headers.get("Origin", "")
        expected = "http://" + self.headers.get("Host", "")
        if (viewer.forbidden(self) or origin.lower() != expected.lower() or not _parse_host(expected[7:])
                or len(self.headers.get_all("Origin", [])) != 1 or len(self.headers.get_all("Host", [])) != 1):
            self._json(403, {"ok": False, "error": "forbidden"})
            return
        if not viewer.authorized(self):
            self._json(401, {"ok": False, "error": "token required"})
            return
        if not viewer.annotations.status()["enabled"]:
            self._json(403, {"ok": False, "error": "annotations are disabled"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"ok": False, "error": "expected application/json"})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                raise ValueError
            value = lengths[0]
            if not value.isascii() or not value.isdigit():
                raise ValueError
            length = int(value)
            if length > MAX_BODY:
                self._json(413, {"ok": False, "error": "annotation exceeds 256 KB"})
                return
            if length < 1:
                raise ValueError
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            record = json.loads(raw)
            result = (viewer.annotations.add_event(record, actor=viewer.actor)
                      if self.path.endswith("/events") else viewer.annotations.add(record))
            self._json(201, result)
        except DISCONNECTED:
            raise
        except AnnotationDenied as exc:
            self._json(403, {"ok": False, "error": str(exc)})
        except (ValueError, RecursionError):
            self._json(400, {"ok": False, "error": "invalid annotation JSON"})
        except CommandError as exc:
            self._json(400, {"ok": False, "error": redact_credentials(str(exc))})
        except Exception:
            self._json(502, {"ok": False, "error": "annotation could not be saved"})

    @_quiet_disconnect
    def do_GET(self):
        viewer: Viewer = self.server.viewer
        try:
            if viewer.forbidden(self):
                self._json(403, {"ok": False, "error": "forbidden"})
                return
            parsed = urlparse(self.path)
            if parsed.path in {"/", "/index.html", "/browse"} and _query_token_matches(self, viewer.token):
                self._redirect("/browse" if parsed.path == "/browse" else "/")
                return
            if not viewer.authorized(self):
                self._json(401, {"ok": False, "error": "token required"})
                return
            if parsed.path in STATIC:
                data, content_type = viewer.static_bytes(parsed.path)
                self._bytes(200, data, content_type)
                return
            if parsed.path.startswith("/api/store/"):
                self._store(parsed.path.removeprefix("/api/store/"), parse_qs(parsed.query, keep_blank_values=True))
                return
            if parsed.path == "/api/annotations/status":
                self._json(200, {**viewer.annotations.status(), "actor": viewer.actor})
                return
            if parsed.path == "/api/annotations/events":
                query = parse_qs(parsed.query, keep_blank_values=True)
                events = viewer.annotations.events(query.get("scope_kind", [""])[0], query.get("scope", [""])[0],
                                                   query.get("since", [None])[0])
                self._json(200, {"events": events, "actor": viewer.actor})
                return
            if parsed.path == "/api/annotations":
                query = parse_qs(parsed.query)
                records = viewer.annotations.list(query.get("scope_kind", [""])[0], query.get("scope", [""])[0])
                self._json(200, {"annotations": records})
                return
            if parsed.path == "/api/catalog":
                self._json(200, viewer.catalog())
                return
            if parsed.path == "/api/manifest":
                item = parse_qs(parsed.query).get("item", [""])[0]
                if not item:
                    raise CommandError("item is required")
                self._json(200, viewer.manifest(item))
                return
            if parsed.path == "/mesh":
                query = parse_qs(parsed.query)
                item = query.get("item", [""])[0]
                part = query.get("part", [""])[0]
                if not item or not part:
                    raise CommandError("item and part are required")
                data = viewer.read_mesh(item, part)
                self._bytes(200, data, "model/gltf-binary")
                return
            self._json(404, {"ok": False, "error": "not found"})
        except DISCONNECTED:
            raise
        except ObjectMissing as exc:
            self._json(404, {"ok": False, "error": redact_credentials(str(exc))})
        except CommandError as exc:
            self._json(400, {"ok": False, "error": redact_credentials(str(exc))})
        except Exception:
            self._json(500, {"ok": False, "error": "internal error"})

    def _store(self, action: str, query: dict) -> None:
        browser = self.server.viewer.browser
        if browser is None:
            raise CommandError("no store configured; set MATERIALIZE_STORAGE")
        key = query.get("key", [""])[0]
        show_repo = query.get("show_repo", [""])[0] == "1"
        if action == "list":
            self._json(200, browser.list(query.get("prefix", [""])[0], query.get("limit", ["100"])[0],
                                         query.get("cursor", [""])[0], show_repo))
        elif action == "home":
            self._json(200, browser.home(show_repo))
        elif action == "part":
            self._json(200, browser.part(query.get("name", [""])[0], query.get("commit", [""])[0],
                                         query.get("root", [""])[0]))
        elif action == "resolve":
            self._json(200, browser.resolve(key))
        elif action == "assembly":
            self._json(200, browser.assembly(query.get("prefix", [""])[0]))
        elif action in {"head", "meta", "slice", "slices"}:
            method = {"head": browser.head, "meta": browser.metadata, "slice": browser.slice,
                      "slices": browser.slices_for}[action]
            self._json(200, method(key))
        elif action in {"get", "mesh"}:
            headers = {}
            if action == "get":
                data, mime = browser.get(key), content_type(key)
            else:
                data, mime, fingerprint = browser.mesh_preview(key)
                etag = fingerprint["etag"]
                if all(32 <= ord(char) < 127 for char in etag):
                    headers = {"X-Object-ETag": etag, "X-Object-Size": str(fingerprint["size"])}
            self._bytes(200, data, mime, {
                **headers,
                "Content-Disposition": "inline",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            })
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def _json(self, status: int, payload: dict | list | None) -> None:
        self._bytes(status, json.dumps(payload).encode(), "application/json")

    @_quiet_disconnect
    def _bytes(self, status: int, data: bytes, content_type: str, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        viewer: Viewer = self.server.viewer
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if 200 <= status < 400 and _query_token_matches(self, viewer.token):
            self.send_header("Set-Cookie", _view_cookie(viewer.token))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    @_quiet_disconnect
    def _redirect(self, location: str) -> None:
        viewer: Viewer = self.server.viewer
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if viewer.token:
            self.send_header("Set-Cookie", _view_cookie(viewer.token))
        self.end_headers()
        self.wfile.write(b"")


def _view_cookie(token: str) -> str:
    return f"materialize_view={token}; Path=/; HttpOnly; SameSite=Strict"


def _query_token(handler) -> str:
    return parse_qs(urlparse(handler.path).query).get("token", [""])[0]
