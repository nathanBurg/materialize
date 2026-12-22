import json
import os
import select
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tools import probe

ROOT = Path(__file__).resolve().parents[1]
PRINTER = ROOT / "target" / "debug" / "materialize-printer"
PROBE = ROOT / "tools" / "probe.py"


@pytest.mark.parametrize("flag", ["--access-code", "--test-print", "--start"])
def test_probe_rejects_sensitive_and_print_options(tmp_path, flag):
    result = subprocess.run(
        [sys.executable, str(PROBE), "--out", str(tmp_path / "log"), flag, "dummy"],
        env={"PRINTER_ACCESS_CODE": "sentinel-private-code"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "sentinel-private-code" not in result.stdout + result.stderr


def test_probe_only_runs_read_only_commands(tmp_path, monkeypatch):
    calls = []

    def run(cmd, *, env, **kwargs):
        assert "MATERIALIZE_ALLOW_INSECURE_X1_CAMERA" not in env
        assert "sentinel-private-code" not in cmd
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b'{"firmware": "test"}')

    monkeypatch.setenv("PRINTER_ACCESS_CODE", "sentinel-private-code")
    monkeypatch.setenv("MATERIALIZE_ALLOW_INSECURE_X1_CAMERA", "1")
    monkeypatch.setattr(subprocess, "run", run)
    out = tmp_path / "session.jsonl"
    assert probe.main(["--out", str(out), "--camera-frames", "1"]) == 0
    assert calls == [
        ["materialize-printer", "status"],
        ["materialize-printer", "frame", "--out", str(tmp_path / "session/frame_0001.jpg")],
    ]


@pytest.mark.skipif(not PRINTER.is_file(), reason="materialize-printer is not built")
def test_probe_records_firmware_and_camera(tmp_path):
    fake = subprocess.Popen(
        [str(PRINTER), "fake", "--serial", "TESTSERIAL", "--model", "a1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        ready, _, _ = select.select([fake.stdout], [], [], 15)
        assert ready
        info = json.loads(fake.stdout.readline())
        env = {**os.environ, **info["env"]}
        env["PATH"] = str(PRINTER.parent) + os.pathsep + env["PATH"]
        out = tmp_path / "session.jsonl"
        frames = tmp_path / "frames"
        proc = subprocess.run(
            [
                sys.executable,
                str(PROBE),
                "--out",
                str(out),
                "--camera-frames",
                "1",
                "--frame-dir",
                str(frames),
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        summary = json.loads(proc.stdout.strip().splitlines()[-1])
        assert summary["ok"] is True
        assert summary["firmware"] == "01.07.00.00"
        assert summary["camera_frames"] == 1
        assert (frames / "frame_0001.jpg").read_bytes().startswith(b"\xff\xd8")
        log = out.read_text()
        assert "testcode" not in log
        assert "01.07.00.00" in log
    finally:
        fake.send_signal(signal.SIGINT)
        try:
            fake.wait(timeout=3)
        except subprocess.TimeoutExpired:
            fake.kill()
