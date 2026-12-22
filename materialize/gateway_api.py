"""HTTP calls to the printer gateway. The access code stays on the gateway."""

import json
import urllib.error
import urllib.request

from materialize.errors import CommandError


class Gateway:
    def __init__(self, base_url: str, token: str, timeout: float = 30):
        if not base_url:
            raise CommandError("set MATERIALIZE_GATEWAY_URL")
        if not token:
            raise CommandError("set MATERIALIZE_GATEWAY_TOKEN")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def status(self) -> dict:
        return self._json("GET", "/v1/status")

    def upload(self, name: str, data: bytes) -> dict:
        boundary = "----materialize"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        body = head + data + tail
        return self._json(
            "POST",
            "/v1/upload",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )

    def start(self, remote_name: str, status: str, **flags) -> dict:
        payload = {"remote_name": remote_name, "status": status, **flags}
        return self._json("POST", "/v1/start", json.dumps(payload).encode(), {"Content-Type": "application/json"})

    def pause(self) -> dict:
        return self._json("POST", "/v1/pause")

    def stop(self) -> dict:
        return self._json("POST", "/v1/stop")

    def frame(self) -> bytes:
        raw = self._bytes("GET", "/v1/frame")
        if not raw.startswith(b"\xff\xd8"):
            raise CommandError("gateway frame is not a JPEG")
        return raw

    def events(self, timeout: float):
        # read1, not read: chunked SSE stays open, and read(n) waits until n
        # bytes arrive or the server hangs up.
        response = self._open(
            "GET",
            "/v1/events",
            headers={"Accept": "text/event-stream"},
            timeout=min(max(timeout, 1), 30),
        )
        sock = getattr(getattr(response, "fp", None), "raw", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(min(max(timeout, 1), 30))
        buf = ""
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                chunk = response.read1(4096)
            except TimeoutError:
                continue
            except OSError as exc:
                raise CommandError(f"status stream failed: {exc}") from exc
            if not chunk:
                break
            buf += chunk.decode("utf-8", "replace")
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                data = []
                for line in block.splitlines():
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                if not data:
                    continue
                try:
                    yield json.loads("\n".join(data))
                except json.JSONDecodeError as exc:
                    raise CommandError(f"status event was not JSON: {exc}") from exc
        else:
            return
        return

    def _json(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None) -> dict:
        raw = self._bytes(method, path, data, headers)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode())
        except json.JSONDecodeError as exc:
            raise CommandError(f"{method} {path} returned non-JSON") from exc
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            raise CommandError(parsed.get("error") or f"{method} {path} failed")
        return parsed

    def _bytes(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None) -> bytes:
        response = self._open(method, path, data, headers, self.timeout)
        return response.read()

    def _open(self, method, path, data=None, headers=None, timeout=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if headers:
            hdrs.update(headers)
        request = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            return urllib.request.urlopen(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise CommandError(f"{method} {path} -> {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise CommandError(f"gateway unreachable: {exc.reason}") from exc
