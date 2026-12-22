import hashlib
import json
import os
import stat
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from materialize import jobs
from materialize.build import normalize_step_bytes
from materialize.cli import main
from materialize.errors import CommandError
from materialize.meta import profile_paths
from materialize.openscad import openscad_argv
from materialize.publish import is_dirty, publish
from materialize.slice import gcode_printer_model, orca_argv, parse_slice_info
from materialize.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]
PART = ROOT / "examples" / "stage_clip" / "part.py"
PROFILES = ROOT / "profiles" / "orca"

SLICE_INFO = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="prediction" value="95"/>
    <metadata key="weight" value=""/>
    <metadata key="printer_model_id" value=""/>
  </plate>
</config>
"""


PRINTABLE_AREA = ["0x0", "256x0", "256x256", "0x256"]
EXAMPLES = ("stage_clip", "calibration_cube", "cam3_mount", "slide_clip", "heatset_boss")
PROFILE_ENV = (
    "MATERIALIZE_PRINTER",
    "MATERIALIZE_PROCESS",
    "MATERIALIZE_FILAMENT",
    "MATERIALIZE_ORCA_MACHINE",
    "MATERIALIZE_ORCA_PROCESS",
    "MATERIALIZE_ORCA_FILAMENT",
)


def _clear_profile_env(monkeypatch):
    for name in PROFILE_ENV:
        monkeypatch.delenv(name, raising=False)


def _as_float(value):
    if isinstance(value, list):
        value = value[0]
    return float(value)


def test_slice_info_warns_on_empty_model_and_weight():
    parsed = parse_slice_info(SLICE_INFO)
    assert parsed["estimated_seconds"] == 95
    assert parsed["estimated_grams"] is None
    assert any("printer model" in note for note in parsed["warnings"])
    assert all("A1" not in note for note in parsed["warnings"])
    assert any("weight" in note for note in parsed["warnings"])


@pytest.mark.parametrize("preset, machine_name, process_name, filament_name", [
    ("x1c", "Bambu Lab X1 Carbon 0.4 nozzle", "0.20mm Standard @BBL X1C", "Bambu PLA Basic @BBL X1C"),
    ("a1", "Bambu Lab A1 0.4 nozzle", "0.20mm Standard @BBL A1", "Bambu PLA Basic @BBL A1"),
    ("p1s", "Bambu Lab P1S 0.4 nozzle", "0.20mm Standard @BBL X1C", "Bambu PLA Basic @BBL X1C"),
])
def test_pinned_profiles_are_flat(monkeypatch, preset, machine_name, process_name, filament_name):
    _clear_profile_env(monkeypatch)
    monkeypatch.setenv("MATERIALIZE_PRINTER", preset)
    paths = profile_paths(PROFILES)
    loaded = {kind: json.loads(path.read_text()) for kind, path in paths.items()}
    for data in loaded.values():
        assert "inherits" not in data
    assert loaded["machine"]["printable_area"] == PRINTABLE_AREA
    assert _as_float(loaded["filament"]["filament_density"]) > 0
    assert machine_name in loaded["process"]["compatible_printers"]
    assert "" in loaded["process"]["compatible_printers"]
    assert paths["machine"].name == f"{machine_name}.json"
    assert paths["process"].name == f"{process_name}.json"
    assert paths["filament"].name == f"{filament_name}.json"


def test_orca_argv_matches_headless_invocation(tmp_path, monkeypatch):
    _clear_profile_env(monkeypatch)
    argv = orca_argv(tmp_path / "model.3mf", tmp_path / "out", profiles=PROFILES, bed="Textured PEI Plate")
    assert argv[1:5] == ["--slice", "0", "--arrange", "1"]
    assert "--curr-bed-type" in argv
    assert argv[argv.index("--curr-bed-type") + 1] == "Textured PEI Plate"
    settings = argv[argv.index("--load-settings") + 1]
    machine, process = settings.split(";")
    assert machine.endswith("Bambu Lab X1 Carbon 0.4 nozzle.json")
    assert process.endswith("0.20mm Standard @BBL X1C.json")
    assert argv[argv.index("--load-filaments") + 1].endswith("Bambu PLA Basic @BBL X1C.json")
    assert argv[argv.index("--export-3mf") + 1] == "job.gcode.3mf"
    assert Path(machine).is_file()

    monkeypatch.setenv("MATERIALIZE_PRINTER", "a1")
    argv = orca_argv(tmp_path / "model.3mf", tmp_path / "out", profiles=PROFILES, bed="Textured PEI Plate")
    settings = argv[argv.index("--load-settings") + 1]
    machine, process = settings.split(";")
    assert machine.endswith("Bambu Lab A1 0.4 nozzle.json")
    assert process.endswith("0.20mm Standard @BBL A1.json")
    assert argv[argv.index("--load-filaments") + 1].endswith("Bambu PLA Basic @BBL A1.json")

    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    monkeypatch.setenv("MATERIALIZE_PROCESS", "structural")
    monkeypatch.setenv("MATERIALIZE_FILAMENT", "generic-pla")
    argv = orca_argv(tmp_path / "model.3mf", tmp_path / "out", profiles=PROFILES, bed="Textured PEI Plate")
    settings = argv[argv.index("--load-settings") + 1]
    machine, process = settings.split(";")
    assert machine.endswith("Bambu Lab P1S 0.4 nozzle.json")
    assert process.endswith("0.20mm Structural @BBL P1S.json")
    assert argv[argv.index("--load-filaments") + 1].endswith("Generic PLA.json")


def test_gcode_header_printer_model(tmp_path):
    import zipfile

    path = tmp_path / "job.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; printer_model = Bambu Lab X1 Carbon\n")
    assert gcode_printer_model(path) == "Bambu Lab X1 Carbon"
    plain = tmp_path / "plain.gcode.3mf"
    plain.write_bytes(b"tiny-gcode")
    assert gcode_printer_model(plain) == ""
    padded = tmp_path / "padded.gcode.3mf"
    body = ("; pad = 1\n" * 4000) + "; printer_model = Bambu Lab X1 Carbon\n; CONFIG_BLOCK_END\n"
    with zipfile.ZipFile(padded, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", body)
    assert gcode_printer_model(padded) == "Bambu Lab X1 Carbon"


def test_openscad_uses_manifold_backend():
    argv = openscad_argv("part.scad", "part.3mf")
    assert argv == ["openscad", "--backend", "manifold", "-o", "part.3mf", "part.scad"]


def test_job_gates_and_reslice(tmp_path):
    job = tmp_path / "job"
    jobs.create(job, "stage_clip", "part.py", {"length": 18})
    with pytest.raises(CommandError, match="slice the job"):
        jobs.approve(job, "slice")
    approved = jobs.approve(job, "design")
    assert approved["status"] == "design_approved"
    assert jobs.approve(job, "design")["status"] == "design_approved"
    (job / "job.gcode.3mf").write_bytes(b"gcode")
    with pytest.raises(CommandError, match="slice QA"):
        jobs.approve(job, "slice")
    _record_slice_pass(job)
    approved = jobs.approve(job, "slice")
    assert approved["status"] == "slice_approved"
    assert approved["gcode_sha256"] == hashlib.sha256(b"gcode").hexdigest()
    assert jobs.transition(job, "design_approved")["status"] == "design_approved"
    jobs.create(job, "stage_clip", "part.py", {"length": 20})
    assert jobs.load(job)["status"] == "draft"
    assert not (job / "job.gcode.3mf").exists()


def write_fake_orca(path: Path) -> None:
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "def grab(flag):\n"
        "    return args[args.index(flag) + 1]\n"
        "out = Path(grab('--outputdir'))\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / grab('--export-3mf')).write_bytes(b'fake-gcode-3mf')\n"
        f"(out / 'slice_info.config').write_text({SLICE_INFO!r})\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def build_sliced_job(tmp_path, monkeypatch):
    orca = tmp_path / "orca"
    write_fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    # The stand-in is a Python script, so the ldd preflight does not apply.
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
    job = tmp_path / "stage_clip"
    assert main(["build", str(PART), "--out", str(job), "--set", "length=18"]) == 0
    assert main(["approve", str(job), "design"]) == 0
    assert main(["slice", str(job)]) == 0
    return job


def test_build_slice_and_reslice_demotes(tmp_path, monkeypatch, capsys):
    job = build_sliced_job(tmp_path, monkeypatch)
    capsys.readouterr()
    assert main(["approve", str(job), "slice"]) == 0
    assert main(["slice", str(job)]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["status"] == "design_approved"
    assert payload["warnings"]
    loaded = jobs.load(job)
    assert loaded["status"] == "design_approved"
    assert "gcode_sha256" not in loaded
    assert loaded["slice"]["printer"] == "x1c"
    assert "X1 Carbon" in loaded["slice"]["profile_names"]["machine"]
    assert (job / "model.step").stat().st_size > 0
    assert (job / "model.stl").stat().st_size > 0
    assert (job / "preview.png").read_bytes().startswith(b"\x89PNG")
    import zipfile

    with zipfile.ZipFile(job / "model.3mf") as archive:
        model = archive.read("3D/3dmodel.model").decode()
    assert "<vertex " in model
    assert "<triangle " in model
    code = main(["print", str(job)])
    err = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 1
    assert err["ok"] is False
    assert "slice_approved" in err["error"]


@pytest.mark.slow
@pytest.mark.parametrize("name", EXAMPLES)
def test_examples_build(tmp_path, name):
    assert main(["build", str(ROOT / "examples" / name / "part.py"), "--out", str(tmp_path / name)]) == 0
    assert (tmp_path / name / "model.3mf").stat().st_size > 0
    assert (tmp_path / name / "model.glb").stat().st_size > 0
    assert json.loads((tmp_path / name / "view.json").read_text())["kind"] == "part"


def test_step_timestamp_and_identical_rebuild(tmp_path):
    first = b"FILE_NAME('Open CASCADE Shape Model','2026-11-03T20:48:20',('Author'),(\n"
    second = b"FILE_NAME('Open CASCADE Shape Model','2026-11-03T20:49:01',('Author'),(\n"
    assert normalize_step_bytes(b"HEADER;\n" + first) == normalize_step_bytes(b"HEADER;\n" + second)
    assert main(["build", str(PART), "--out", str(tmp_path / "a")]) == 0
    text = (tmp_path / "a" / "model.step").read_text(errors="replace")
    assert "1970-01-01T00:00:00" in text
    time.sleep(2)
    assert main(["build", str(PART), "--out", str(tmp_path / "b"), "--set", "length=18"]) == 0
    for name in ("model.step", "model.stl", "model.3mf", "model.glb", "preview.png"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def _gcode_with_model(path: Path, model: str, tail: bytes = b"") -> None:
    body = f"; printer_model = {model}\n; CONFIG_BLOCK_END\n".encode() + tail
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", body)


def _record_slice_pass(job: Path) -> None:
    from materialize.meta import sha256_file

    manifest = jobs.load(job)
    manifest["slice_qa"] = {
        "ok": True,
        "gcode_sha256": sha256_file(job / "job.gcode.3mf"),
        "findings": [],
    }
    jobs.save(job, manifest)


def test_failed_slice_cannot_be_approved(tmp_path, monkeypatch):
    orca = tmp_path / "orca"
    write_fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
    module = tmp_path / "part.py"
    module.write_text(
        "HOLES = [{'x': 0, 'y': 0, 'radius': 5, 'z': 0.2, 'depth': 2.0}]\n",
        encoding="utf-8",
    )
    job = tmp_path / "job"
    jobs.create(job, "clip", str(module), {})
    (job / "model.3mf").write_bytes(b"mesh")
    jobs.approve(job, "design")
    assert main(["slice", str(job)]) == 1
    saved = jobs.load(job)
    assert saved["status"] != "slice_approved"
    assert saved["slice_qa"]["ok"] is False
    assert saved["slice_qa"]["gcode_sha256"]
    assert (job / "job.gcode.3mf").is_file()
    assert main(["approve", str(job), "slice"]) == 1
    assert jobs.load(job)["status"] != "slice_approved"


def _stamp_slice(job: Path, printer: str) -> None:
    from materialize.meta import PRESETS

    names = dict(PRESETS[printer])
    manifest = jobs.load(job)
    manifest["slice"] = {
        "printer": printer,
        "profile_names": names,
        "profiles": {"machine": {"name": names["machine"], "sha256": "abc"}},
        "bed_type": "Textured PEI Plate",
        "warnings": ["slice_info printer model id is empty"],
    }
    jobs.save(job, manifest)


SLICE_PUBLISH_SHA = "a" * 40


def _slice_dirs(store, prefix: str) -> list[str]:
    root = store.root / "parts" / SLICE_PUBLISH_SHA / "cube" / prefix / "slices"
    if not root.is_dir():
        return []
    return sorted(path.name for path in root.iterdir())


def test_publish_versions_the_recorded_preset(tmp_path, monkeypatch):
    _clear_profile_env(monkeypatch)
    monkeypatch.setenv("MATERIALIZE_PRINTER", "a1")
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", SLICE_PUBLISH_SHA)
    repo = tmp_path / "repo"
    repo.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "materialize",
            "GIT_AUTHOR_EMAIL": "materialize@example.com",
            "GIT_COMMITTER_NAME": "materialize",
            "GIT_COMMITTER_EMAIL": "materialize@example.com",
        }
    )
    subprocess.check_call(["git", "init"], cwd=repo, env=env)
    (repo / "a.txt").write_text("a\n")
    subprocess.check_call(["git", "add", "a.txt"], cwd=repo, env=env)
    subprocess.check_call(["git", "commit", "-m", "init"], cwd=repo, env=env)
    job = tmp_path / "job"
    jobs.create(job, "cube", "part.py", {})
    (job / "model.3mf").write_bytes(b"mesh")
    (job / "preview.png").write_bytes(b"png")
    _gcode_with_model(job / "job.gcode.3mf", "Bambu Lab X1 Carbon")
    jobs.approve(job, "design")
    _stamp_slice(job, "x1c")
    store = LocalStore(tmp_path / "store")

    with pytest.raises(CommandError, match="no printer preset"):
        bare = tmp_path / "bare"
        jobs.create(bare, "cube", "part.py", {})
        (bare / "model.3mf").write_bytes(b"mesh")
        (bare / "job.gcode.3mf").write_bytes(b"gcode")
        jobs.approve(bare, "design")
        publish(bare, store, repo=repo)
    assert not (store.root / "parts").exists()

    first = publish(job, store, repo=repo)
    digest = hashlib.sha256((job / "job.gcode.3mf").read_bytes()).hexdigest()
    assert first["printer"] == "x1c"
    assert first["slice_prefix"] == f"parts/{SLICE_PUBLISH_SHA}/cube/x1c/slices/{digest[:12]}"
    assert first["part_prefix"] == f"parts/{SLICE_PUBLISH_SHA}/cube"
    assert (store.root / "parts" / SLICE_PUBLISH_SHA / "cube" / "model.3mf").read_bytes() == b"mesh"
    assert not (store.root / "parts" / SLICE_PUBLISH_SHA / "cube" / "a1").exists()
    gcode_key = store.root / first["slice_prefix"] / "job.gcode.3mf"
    assert gcode_printer_model(gcode_key) == "Bambu Lab X1 Carbon"
    assert (store.root / first["slice_prefix"] / "preview.png").read_bytes() == b"png"
    part_meta = json.loads((store.root / "parts" / SLICE_PUBLISH_SHA / "cube" / "meta.json").read_text())
    assert part_meta["files"]["model.3mf"]["sha256"]
    assert part_meta["slice"] == {
        "printer": "x1c", "sha12": digest[:12], "key": f"{first['slice_prefix']}/job.gcode.3mf",
    }
    assert "printer" not in part_meta
    assert "status" not in part_meta
    assert "dirty" not in part_meta
    slice_meta = json.loads((store.root / first["slice_prefix"] / "meta.json").read_text())
    assert slice_meta["printer"] == "x1c"
    assert slice_meta["printer_model"] == "Bambu Lab X1 Carbon"
    assert "X1 Carbon" in slice_meta["profile_names"]["machine"]
    assert "status" not in slice_meta
    assert _slice_dirs(store, "x1c") == [digest[:12]]

    _record_slice_pass(job)
    jobs.approve(job, "slice")
    assert jobs.load(job)["status"] == "slice_approved"
    stamped = (store.root / first["slice_prefix"] / "meta.json").stat().st_mtime_ns
    again = publish(job, store, repo=repo)
    assert again["slice_prefix"] == first["slice_prefix"]
    assert (store.root / first["slice_prefix"] / "meta.json").stat().st_mtime_ns == stamped

    _gcode_with_model(job / "job.gcode.3mf", "Bambu Lab A1")
    with pytest.raises(CommandError, match="does not match recorded preset x1c"):
        publish(job, store, repo=repo)
    assert gcode_key.read_bytes().startswith(b"PK")
    assert gcode_printer_model(gcode_key) == "Bambu Lab X1 Carbon"
    assert not (store.root / "parts" / SLICE_PUBLISH_SHA / "cube" / "a1").exists()
    assert _slice_dirs(store, "x1c") == [digest[:12]]

    (job / "model.3mf").write_bytes(b"mesh-b")
    _gcode_with_model(job / "job.gcode.3mf", "Bambu Lab X1 Carbon", b"v2")
    with pytest.raises(CommandError, match="different content"):
        publish(job, store, repo=repo)
    assert (store.root / "parts" / SLICE_PUBLISH_SHA / "cube" / "model.3mf").read_bytes() == b"mesh"
    assert _slice_dirs(store, "x1c") == [digest[:12]]

    (job / "model.3mf").write_bytes(b"mesh")
    second = publish(job, store, repo=repo)
    second_digest = hashlib.sha256((job / "job.gcode.3mf").read_bytes()).hexdigest()
    assert second["slice_prefix"] == f"parts/{SLICE_PUBLISH_SHA}/cube/x1c/slices/{second_digest[:12]}"
    assert second_digest[:12] != digest[:12]
    assert _slice_dirs(store, "x1c") == sorted([digest[:12], second_digest[:12]])
    assert (store.root / first["slice_prefix"] / "job.gcode.3mf").is_file()
    republish = publish(job, store, repo=repo)
    assert republish["slice_prefix"] == second["slice_prefix"]
    assert _slice_dirs(store, "x1c") == sorted([digest[:12], second_digest[:12]])


def test_retry_failed_job_requires_the_same_hash(tmp_path):
    job = tmp_path / "job"
    jobs.create(job, "cube", "part.py", {})
    jobs.approve(job, "design")
    (job / "job.gcode.3mf").write_bytes(b"gcode")
    _record_slice_pass(job)
    jobs.approve(job, "slice")
    jobs.transition(job, "queued")
    jobs.transition(job, "printing")
    jobs.transition(job, "failed")
    assert main(["retry", str(job)]) == 0
    assert jobs.load(job)["status"] == "slice_approved"
    jobs.transition(job, "queued")
    jobs.transition(job, "printing")
    jobs.transition(job, "failed")
    (job / "job.gcode.3mf").write_bytes(b"changed")
    code = main(["retry", str(job)])
    assert code == 1
    assert jobs.load(job)["status"] == "failed"


def test_publish_refuses_dirty_tree_and_conflicting_prefix(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "materialize",
            "GIT_AUTHOR_EMAIL": "materialize@example.com",
            "GIT_COMMITTER_NAME": "materialize",
            "GIT_COMMITTER_EMAIL": "materialize@example.com",
        }
    )
    subprocess.check_call(["git", "init"], cwd=repo, env=env)
    (repo / "a.txt").write_text("a\n")
    subprocess.check_call(["git", "add", "a.txt"], cwd=repo, env=env)
    subprocess.check_call(["git", "commit", "-m", "init"], cwd=repo, env=env)
    assert is_dirty(repo) is False

    job = tmp_path / "job"
    jobs.create(job, "cube", "part.py", {})
    jobs.approve(job, "design")
    (job / "model.3mf").write_bytes(b"mesh-a")
    _clear_profile_env(monkeypatch)
    monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
    sha = "deadbeef" * 5
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", sha)
    store = LocalStore(tmp_path / "store")

    (repo / "a.txt").write_text("b\n")
    assert is_dirty(repo) is True
    with pytest.raises(CommandError, match="dirty"):
        publish(job, store, repo=repo)
    first = publish(job, store, allow_dirty=True, repo=repo)
    assert first["prefix"] == f"parts/{sha}/cube"
    assert first["slice_prefix"] == ""
    meta = json.loads((store.root / first["prefix"] / "meta.json").read_text())
    assert meta["dirty"] is True
    assert len(meta["diff_sha256"]) == 64
    assert "status" not in meta
    publish(job, store, allow_dirty=True, repo=repo)

    (repo / "a.txt").write_text("c\n")
    with pytest.raises(CommandError, match="meta.json"):
        publish(job, store, allow_dirty=True, repo=repo)
    (repo / "a.txt").write_text("b\n")

    (job / "model.3mf").write_bytes(b"mesh-b")
    with pytest.raises(CommandError, match="different content"):
        publish(job, store, allow_dirty=True, repo=repo)
    assert (store.root / "parts" / sha / "cube" / "model.3mf").read_bytes() == b"mesh-a"
