"""Print recording against a tiny HTTP stand-in, then the real gateway when it is built."""

import hashlib
import json
import os
import select
import signal
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from materialize import jobs
from materialize.cli import main
from materialize.errors import CommandError
from materialize.gateway_api import Gateway
from materialize.print_job import run as run_print
import pytest

from tests.conftest import ISOLATED_ENV
from tests.test_pipeline import _record_slice_pass, build_sliced_job

ROOT = Path(__file__).resolve().parents[1]
PRINTER = ROOT / "target" / "debug" / "materialize-printer"
GATEWAY_BIN = ROOT / "target" / "debug" / "materialize-gateway"
JPEG = b"\xff\xd8\xff\xd9"
FAKE_GCODE_SHA = hashlib.sha256(b"fake-gcode-3mf").hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        return

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") != "Bearer sekret":
            body = b'{"ok":false,"error":"bearer token required"}'
            self._send(401, body, "application/json")
            return False
        return True

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authorized():
            return
        if self.path == "/v1/frame":
            self._send(200, JPEG, "image/jpeg")
            return
        if self.path == "/v1/events":
            body = (
                b'data: {"gcode_state":"RUNNING","percent":30}\n\n'
                b'data: {"gcode_state":"FINISH","percent":100}\n\n'
            )
            self._send(200, body, "text/event-stream")
            return
        if self.path == "/v1/status":
            self._send(200, b'{"ok":true,"status":{"gcode_state":"IDLE"}}', "application/json")
            return
        self._send(404, b'{"ok":false,"error":"nope"}', "application/json")

    def do_POST(self):
        if not self._authorized():
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if self.path == "/v1/upload":
            self.server.uploaded = raw
            self._send(200, b'{"ok":true,"remote_name":"job.gcode.3mf","bytes":1}', "application/json")
            return
        if self.path == "/v1/start":
            body = json.loads(raw.decode() or "{}")
            if body.get("status") != "slice_approved":
                self._send(403, b'{"ok":false,"error":"gateway only starts slice_approved jobs"}', "application/json")
                return
            if body.get("gcode_sha256") != FAKE_GCODE_SHA:
                self._send(403, b'{"ok":false,"error":"uploaded gcode does not match the approved hash"}', "application/json")
                return
            self._send(200, b'{"ok":true,"status":"queued"}', "application/json")
            return
        self._send(404, b'{"ok":false,"error":"nope"}', "application/json")


def _child_env(updates: dict) -> dict:
    env = os.environ.copy()
    for name in ISOLATED_ENV:
        env.pop(name, None)
    env.update(updates)
    return env


def serve():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.uploaded = b""
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


def test_print_records_outcome(tmp_path, monkeypatch, capsys):
    httpd = serve()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        gateway = Gateway(url, "sekret")
        with pytest.raises(CommandError, match="403"):
            gateway.start("job.gcode.3mf", "draft")
        monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
        monkeypatch.delenv("MATERIALIZE_ORCA_MACHINE", raising=False)
        monkeypatch.delenv("MATERIALIZE_ORCA_PROCESS", raising=False)
        monkeypatch.delenv("MATERIALIZE_ORCA_FILAMENT", raising=False)
        job = build_sliced_job(tmp_path, monkeypatch)
        capsys.readouterr()
        assert main(["approve", str(job), "slice"]) == 0
        store = tmp_path / "store"
        monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
        monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(store))
        monkeypatch.setenv("MATERIALIZE_GATEWAY_URL", url)
        monkeypatch.setenv("MATERIALIZE_GATEWAY_TOKEN", "sekret")
        sha = "a" * 40
        monkeypatch.setenv("MATERIALIZE_GIT_SHA", sha)
        assert main(["publish", str(job), "--allow-dirty"]) == 0
        assert main(["print", str(job)]) == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        printed = lines[-1]
        assert printed["ok"] is True
        assert printed["status"] == "done"
        assert printed["gcode_state"] == "FINISH"
        assert printed["frames"] == 1
        outcome = json.loads(Path(printed["outcome"]).read_text())
        frame = Path(printed["outcome"]).parent / outcome["frames"][0]["path"]
        assert frame.read_bytes().startswith(b"\xff\xd8")
        status = (Path(printed["outcome"]).parent / "status.jsonl").read_text()
        assert "FINISH" in status
        assert "RUNNING" in status
        sha12 = FAKE_GCODE_SHA[:12]
        part_meta = json.loads((store / "parts" / sha / "stage_clip" / "meta.json").read_text())
        assert part_meta["files"]["model.3mf"]["sha256"]
        assert "printer" not in part_meta
        assert "status" not in part_meta
        meta = json.loads(
            (store / "parts" / sha / "stage_clip" / "x1c" / "slices" / sha12 / "meta.json").read_text()
        )
        assert meta["printer"] == "x1c"
        assert "status" not in meta
        assert meta["bed_type"] == "Textured PEI Plate"
        assert "X1 Carbon" in meta["profiles"]["machine"]["name"]
        assert meta["profiles"]["machine"]["sha256"]
        assert meta["profile_names"]["machine"]
        assert any("printer model" in note for note in meta["warnings"])
        assert (store / "parts" / sha / "stage_clip" / "model.3mf").is_file()
        run_key = store / "runs" / printed["run_id"] / "outcome.json"
        assert run_key.is_file()
        assert b"fake-gcode-3mf" in httpd.uploaded
    finally:
        httpd.shutdown()


def test_print_runs_when_artifacts_are_disabled(tmp_path, monkeypatch, capsys):
    httpd = serve()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        job = build_sliced_job(tmp_path, monkeypatch)
        capsys.readouterr()
        assert main(["approve", str(job), "slice"]) == 0
        (tmp_path / "materialize.toml").write_text(
            '[storage]\nbackend = "local"\nroot = "data/store"\n\n[storage.artifacts]\nenabled = false\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("MATERIALIZE_GATEWAY_URL", url)
        monkeypatch.setenv("MATERIALIZE_GATEWAY_TOKEN", "sekret")
        assert main(["print", str(job)]) == 0
        printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert printed["ok"] is True
        assert printed["status"] == "done"
        assert Path(printed["outcome"]).is_file()
        assert not (tmp_path / "data" / "store").exists()
    finally:
        httpd.shutdown()


def _read_ready(proc, timeout=15):
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    if not ready:
        err = proc.stderr.read() if proc.stderr else ""
        raise AssertionError(f"no json line from {proc.args}: {err}")
    return json.loads(proc.stdout.readline())


@pytest.mark.skipif(not (PRINTER.is_file() and GATEWAY_BIN.is_file()), reason="rust binaries are not built")
def test_real_gateway_loop(tmp_path, monkeypatch, capsys):
    fake = subprocess.Popen(
        [str(PRINTER), "fake", "--serial", "TESTSERIAL", "--model", "a1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    gateway = None
    try:
        ready = _read_ready(fake)
        assert ready["ok"] is True
        assert ready["camera"] == "jpeg"
        assert "export PRINTER_HOST=" in ready["shell"]
        assert ready["env"]["PRINTER_MODEL"] == "a1"
        env = _child_env(
            {
                "PRINTER_HOST": "127.0.0.1",
                "PRINTER_SERIAL": ready["serial"],
                "PRINTER_ACCESS_CODE": ready["access_code"],
                "PRINTER_MODEL": "a1",
                "PRINTER_MQTT_PORT": str(ready["mqtt_port"]),
                "PRINTER_FTP_PORT": str(ready["ftp_port"]),
                "PRINTER_CAMERA_PORT": str(ready["camera_port"]),
                "MATERIALIZE_GATEWAY_TOKEN": "sekret",
                "MATERIALIZE_GATEWAY_BIND": "127.0.0.1:0",
                "MATERIALIZE_RATE_PER_MINUTE": "1000",
            }
        )
        gateway = subprocess.Popen(
            [str(GATEWAY_BIN)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        listening = _read_ready(gateway)
        assert listening["event"] == "listening"
        url = "http://" + listening["bind"]
        job = build_sliced_job(tmp_path, monkeypatch)
        capsys.readouterr()
        assert main(["approve", str(job), "slice"]) == 0
        store = tmp_path / "store"
        monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
        monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(store))
        monkeypatch.setenv("MATERIALIZE_GATEWAY_URL", url)
        monkeypatch.setenv("MATERIALIZE_GATEWAY_TOKEN", "sekret")
        monkeypatch.setenv("MATERIALIZE_GIT_SHA", "abc123")
        monkeypatch.setenv("MATERIALIZE_PRINT_TIMEOUT", "20")
        assert main(["print", str(job)]) == 0
        printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert printed["status"] == "done"
        assert printed["gcode_state"] == "FINISH"
        outcome_path = Path(printed["outcome"])
        outcome = json.loads(outcome_path.read_text())
        frame = outcome_path.parent / outcome["frames"][0]["path"]
        assert frame.read_bytes().startswith(b"\xff\xd8")
        assert "FINISH" in (outcome_path.parent / "status.jsonl").read_text()
        assert main(["status"]) == 0
        status = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert status["ok"] is True
    finally:
        if gateway is not None:
            gateway.send_signal(signal.SIGTERM)
            gateway.wait(timeout=5)
        fake.send_signal(signal.SIGINT)
        try:
            fake.wait(timeout=3)
        except subprocess.TimeoutExpired:
            fake.kill()


class _CameraDown:
    def upload(self, name, data):
        return {}

    def start(self, remote, status, **flags):
        assert flags.get("gcode_sha256")
        return {}

    def frame(self):
        raise CommandError("GET /v1/frame -> 502: camera: X1 RTSPS camera failed")

    def events(self, timeout):
        yield {"gcode_state": "RUNNING", "percent": 10}
        yield {"gcode_state": "FINISH", "percent": 100}


def test_frame_failure_still_writes_outcome(tmp_path):
    job = tmp_path / "job"
    jobs.create(job, "cube", "part.py", {})
    jobs.approve(job, "design")
    (job / "job.gcode.3mf").write_bytes(b"fake-gcode-3mf")
    _record_slice_pass(job)
    jobs.approve(job, "slice")
    result = run_print(job, _CameraDown(), runs_root=tmp_path / "runs")
    assert result["status"] == "done"
    assert result["frames"] == 0
    assert result["warnings"]
    outcome_path = Path(result["outcome"])
    outcome = json.loads(outcome_path.read_text())
    assert outcome["status"] == "done"
    assert outcome["gcode_state"] == "FINISH"
    status = (outcome_path.parent / "status.jsonl").read_text()
    assert '"event": "warning"' in status
    assert "RTSPS" in status
    assert "FINISH" in status
    assert jobs.load(job)["status"] == "done"


@pytest.mark.skipif(not (PRINTER.is_file() and GATEWAY_BIN.is_file()), reason="rust binaries are not built")
def test_x1_fake_print_writes_outcome(tmp_path, monkeypatch, capsys):
    fake = subprocess.Popen(
        [str(PRINTER), "fake", "--serial", "TESTSERIAL", "--model", "x1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    gateway = None
    try:
        ready = _read_ready(fake)
        assert ready["camera"] == "none"
        env = _child_env(
            {
                "PRINTER_HOST": "127.0.0.1",
                "PRINTER_SERIAL": ready["serial"],
                "PRINTER_ACCESS_CODE": ready["access_code"],
                "PRINTER_MODEL": "x1",
                "PRINTER_MQTT_PORT": str(ready["mqtt_port"]),
                "PRINTER_FTP_PORT": str(ready["ftp_port"]),
                "PRINTER_CAMERA_PORT": str(ready["camera_port"]),
                "MATERIALIZE_GATEWAY_TOKEN": "sekret",
                "MATERIALIZE_GATEWAY_BIND": "127.0.0.1:0",
                "MATERIALIZE_RATE_PER_MINUTE": "1000",
            }
        )
        gateway = subprocess.Popen(
            [str(GATEWAY_BIN)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        listening = _read_ready(gateway)
        assert listening["event"] == "listening"
        job = build_sliced_job(tmp_path, monkeypatch)
        capsys.readouterr()
        assert main(["approve", str(job), "slice"]) == 0
        store = tmp_path / "store"
        monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
        monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(store))
        monkeypatch.setenv("MATERIALIZE_GATEWAY_URL", "http://" + listening["bind"])
        monkeypatch.setenv("MATERIALIZE_GATEWAY_TOKEN", "sekret")
        monkeypatch.setenv("MATERIALIZE_PRINT_TIMEOUT", "20")
        assert main(["print", str(job)]) == 0
        printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert printed["status"] == "done"
        assert printed["gcode_state"] == "FINISH"
        assert printed["frames"] == 0
        assert (store / "runs" / printed["run_id"] / "outcome.json").is_file()
        assert not (ROOT / "data" / "store" / "runs" / printed["run_id"]).exists()
        outcome_path = Path(printed["outcome"])
        outcome = json.loads(outcome_path.read_text())
        assert outcome["status"] == "done"
        status = (outcome_path.parent / "status.jsonl").read_text()
        assert "warning" in status
        assert "FINISH" in status
        assert jobs.load(job)["status"] == "done"
    finally:
        if gateway is not None:
            gateway.send_signal(signal.SIGTERM)
            gateway.wait(timeout=5)
        fake.send_signal(signal.SIGINT)
        try:
            fake.wait(timeout=3)
        except subprocess.TimeoutExpired:
            fake.kill()
