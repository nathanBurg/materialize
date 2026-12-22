"""OrcaSlicer library preflight: ldd output, package names, missing binary."""

import json
from pathlib import Path

import pytest

from materialize.cli import main
from materialize.errors import CommandError
from materialize.jobs import approve, create
from materialize.preflight import check_orca_libraries
from materialize.slice import slice_job
from tests.test_pipeline import write_fake_orca

ROOT = Path(__file__).resolve().parents[1]

ALL_FOUND = """\
	linux-vdso.so.1 (0x00007ffe00000000)
	libGLU.so.1 => /usr/lib/x86_64-linux-gnu/libGLU.so.1 (0x00007f0000001000)
	libsoup-3.0.so.0 => /usr/lib/x86_64-linux-gnu/libsoup-3.0.so.0 (0x00007f0000002000)
	libwebkit2gtk-4.1.so.0 => /usr/lib/x86_64-linux-gnu/libwebkit2gtk-4.1.so.0 (0x00007f0000003000)
	libjavascriptcoregtk-4.1.so.0 => /usr/lib/x86_64-linux-gnu/libjavascriptcoregtk-4.1.so.0 (0x00007f0000004000)
	libmspack.so.0 => /usr/lib/x86_64-linux-gnu/libmspack.so.0 (0x00007f0000005000)
	libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f0000006000)
	/lib64/ld-linux-x86-64.so.2 (0x00007f0000007000)
"""

SOME_MISSING = """\
	libGLU.so.1 => not found
	libsoup-3.0.so.0 => not found
	libwebkit2gtk-4.1.so.0 => /usr/lib/x86_64-linux-gnu/libwebkit2gtk-4.1.so.0 (0x00007f0000003000)
	libjavascriptcoregtk-4.1.so.0 => not found
	libmspack.so.0 => not found
	libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f0000006000)
"""

HOST_PACKAGES = (
    "libglu1-mesa",
    "libsoup-3.0-0",
    "libwebkit2gtk-4.1-0",
    "libjavascriptcoregtk-4.1-0",
    "libmspack0t64",
)


def _write_elf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF" + b"\x00" * 32)
    path.chmod(0o755)
    return path


def _payload(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip())


def test_preflight_all_libraries_found(tmp_path, monkeypatch, capsys):
    binary = _write_elf(tmp_path / "bin" / "orca-slicer")
    monkeypatch.setenv("ORCA_SLICER", str(binary))
    monkeypatch.setattr("materialize.preflight.ldd_output", lambda path: ALL_FOUND)
    assert main(["preflight"]) == 0
    payload = _payload(capsys)
    assert payload["ok"] is True
    assert payload["command"] == "preflight"
    assert payload["binary"] == str(binary)
    assert payload["missing"] == []
    for package in HOST_PACKAGES:
        assert package not in payload.get("error", "")


def test_preflight_maps_missing_libraries_to_packages(tmp_path, monkeypatch, capsys):
    binary = _write_elf(tmp_path / "bin" / "orca-slicer")
    monkeypatch.setenv("ORCA_SLICER", str(binary))
    monkeypatch.setattr("materialize.preflight.ldd_output", lambda path: SOME_MISSING)
    assert main(["preflight"]) == 1
    payload = _payload(capsys)
    assert payload["ok"] is False
    assert payload["command"] == "preflight"
    error = payload["error"]
    assert f"OrcaSlicer at {binary} is missing shared libraries:" in error
    assert "libGLU.so.1: install libglu1-mesa" in error
    assert "libsoup-3.0.so.0: install libsoup-3.0-0" in error
    assert "libjavascriptcoregtk-4.1.so.0: install libjavascriptcoregtk-4.1-0" in error
    assert "libmspack.so.0: install libmspack0t64" in error
    assert "Debian 12 and Ubuntu 22.04 provide this library in libmspack0" in error
    assert "sudo apt-get install libglu1-mesa libsoup-3.0-0 libjavascriptcoregtk-4.1-0 libmspack0t64" in error
    assert "libwebkit2gtk-4.1.so.0" not in error
    assert "libc.so.6" not in error
    assert "MATERIALIZE_SKIP_ORCA_PREFLIGHT=1" in error


def test_preflight_missing_binary(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "squashfs-root" / "bin" / "orca-slicer"
    monkeypatch.setenv("ORCA_SLICER", str(missing))
    assert main(["preflight"]) == 1
    payload = _payload(capsys)
    assert payload["ok"] is False
    assert payload["command"] == "preflight"
    assert f"OrcaSlicer binary was not found ({missing})" in payload["error"]
    assert "squashfs-root/bin/orca-slicer" in payload["error"]


def test_preflight_wrapper_without_extracted_binary(tmp_path, monkeypatch, capsys):
    wrapper = tmp_path / "orca-slicer.sh"
    wrapper.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("ORCA_SLICER", str(wrapper))
    assert main(["preflight"]) == 1
    payload = _payload(capsys)
    assert f"OrcaSlicer binary was not found ({wrapper})" in payload["error"]
    assert "ORCA_ROOT" in payload["error"]


def test_preflight_reports_unmapped_library(tmp_path, monkeypatch, capsys):
    binary = _write_elf(tmp_path / "bin" / "orca-slicer")
    monkeypatch.setenv("ORCA_SLICER", str(binary))
    monkeypatch.setattr(
        "materialize.preflight.ldd_output",
        lambda path: "\tlibfoo.so.1 => not found\n\tlibc.so.6 => /lib/libc.so.6 (0x1)\n",
    )
    assert main(["preflight"]) == 1
    error = _payload(capsys)["error"]
    assert "libfoo.so.1: not found, and no apt package is mapped for this library" in error
    assert "sudo apt-get install" not in error


def test_slice_fails_before_orca_when_libraries_are_missing(tmp_path, monkeypatch):
    binary = _write_elf(tmp_path / "bin" / "orca-slicer")
    monkeypatch.setenv("ORCA_SLICER", str(binary))
    monkeypatch.setattr(
        "materialize.preflight.ldd_output",
        lambda path: "\tlibsoup-3.0.so.0 => not found\n",
    )

    def fail_run(*args, **kwargs):
        raise AssertionError("orca should not start")

    monkeypatch.setattr("materialize.slice.subprocess.run", fail_run)
    job = tmp_path / "job"
    create(job, "clip", "part.py", {})
    approve(job, "design")
    (job / "model.3mf").write_bytes(b"3mf")
    with pytest.raises(CommandError, match="libsoup-3.0-0"):
        slice_job(job)
    assert not (job / "slice_out").exists()


def test_slice_skips_library_check(tmp_path, monkeypatch):
    orca = tmp_path / "orca"
    write_fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")

    def fail_ldd(path):
        raise AssertionError("ldd should not run")

    monkeypatch.setattr("materialize.preflight.ldd_output", fail_ldd)
    job = tmp_path / "job"
    create(job, "clip", "part.py", {})
    approve(job, "design")
    (job / "model.3mf").write_bytes(b"3mf")
    result = slice_job(job)
    assert result["status"] == "design_approved"
    assert (job / "job.gcode.3mf").is_file()


def test_ldd_uses_appimage_library_path(tmp_path, monkeypatch):
    root = tmp_path / "squashfs-root"
    binary = _write_elf(root / "bin" / "orca-slicer")
    private = root / "lib" / "orca-runtime"
    private.mkdir(parents=True)
    monkeypatch.setenv("ORCA_SLICER", str(binary))
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["env"] = kwargs.get("env", {})

        class Proc:
            returncode = 0
            stdout = "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x1)\n"
            stderr = ""

        return Proc()

    monkeypatch.setattr("materialize.preflight.subprocess.run", fake_run)
    result = check_orca_libraries()
    assert result["binary"] == str(binary)
    assert result["missing"] == []
    assert seen["argv"] == ["ldd", str(binary)]
    assert seen["env"]["LD_LIBRARY_PATH"] == f"{private}:{binary.parent}"


def test_wrapper_resolves_orca_root_binary(tmp_path, monkeypatch):
    root = tmp_path / "squashfs-root"
    binary = _write_elf(root / "bin" / "orca-slicer")
    wrapper = tmp_path / "orca-slicer.sh"
    wrapper.write_text("#!/bin/sh\nexec \"$ORCA_ROOT/bin/orca-slicer\" \"$@\"\n")
    monkeypatch.setenv("ORCA_ROOT", str(root))
    monkeypatch.setenv("ORCA_SLICER", str(wrapper))
    seen = {}

    def fake_ldd(path):
        seen["path"] = path
        return ALL_FOUND

    monkeypatch.setattr("materialize.preflight.ldd_output", fake_ldd)
    result = check_orca_libraries()
    assert seen["path"] == binary
    assert result["binary"] == str(binary)


def test_apprun_symlink_resolves_to_extracted_binary(tmp_path, monkeypatch):
    root = tmp_path / "squashfs-root"
    binary = _write_elf(root / "bin" / "orca-slicer")
    apprun = root / "AppRun"
    apprun.write_text("#!/bin/sh\nexec \"$HERE/bin/orca-slicer\" \"$@\"\n")
    apprun.chmod(0o755)
    link = tmp_path / "orca-slicer"
    link.symlink_to(apprun)
    monkeypatch.setenv("ORCA_SLICER", str(link))
    seen = {}

    def fake_ldd(path):
        seen["path"] = path
        return ALL_FOUND

    monkeypatch.setattr("materialize.preflight.ldd_output", fake_ldd)
    result = check_orca_libraries()
    assert seen["path"] == binary
    assert result["binary"] == str(binary)


def test_elf_apprun_prefers_extracted_binary(tmp_path, monkeypatch):
    root = tmp_path / "opt" / "orca"
    binary = _write_elf(root / "bin" / "orca-slicer")
    apprun = _write_elf(root / "AppRun")
    link = tmp_path / "bin" / "orca-slicer"
    link.parent.mkdir()
    link.symlink_to(apprun)
    monkeypatch.setenv("ORCA_SLICER", str(link))
    seen = {}

    def fake_ldd(path):
        seen["path"] = path
        return ALL_FOUND

    monkeypatch.setattr("materialize.preflight.ldd_output", fake_ldd)
    result = check_orca_libraries()
    assert seen["path"] == binary
    assert result["binary"] == str(binary)
    assert seen["path"] != apprun


def test_apt_package_list_includes_orca_host_libraries():
    text = (ROOT / "tools" / "apt-packages.txt").read_text()
    packages = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    for name in HOST_PACKAGES:
        assert name in packages
    assert any("libmspack0" in line and "libmspack0t64" not in line for line in text.splitlines())
    assert "tools/apt-packages.txt" in (ROOT / "Dockerfile").read_text()
    assert "tools/apt-packages.txt" in (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    readme = (ROOT / "README.md").read_text()
    orca_readme = (ROOT / "profiles" / "orca" / "README.md").read_text()
    for name in HOST_PACKAGES:
        assert name in readme
        assert name in orca_readme
    assert "libmspack0" in readme.replace("libmspack0t64", "")
    assert "libmspack0" in orca_readme.replace("libmspack0t64", "")
