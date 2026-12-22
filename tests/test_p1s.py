"""P1S profiles, structural preset, and heat-set boss modifiers."""

import json
import os
import stat
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from materialize.bosscheck import verify_gcode, verify_job
from materialize.cli import main
from materialize.errors import CommandError
from materialize.meta import printer_key, profile_paths, resolve_profile_names
from materialize.print_spec import InsertBoss, PrintSpec, load_print_json, normalize_spec, solid_cylinder
from materialize.publish import _header_agrees

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "profiles" / "orca"
HEATSET = ROOT / "examples" / "heatset_boss" / "part.py"
NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"

M3 = InsertBoss("m3", (8.0, 8.0, 8.0), (0.0, 0.0, -1.0), 4.0, 5.8, 2.0)


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def test_p1s_machine_is_the_official_preset():
    machine = _load(PROFILES / "machine" / "Bambu Lab P1S 0.4 nozzle.json")
    x1c = _load(PROFILES / "machine" / "Bambu Lab X1 Carbon 0.4 nozzle.json")
    assert machine["printer_model"] == "Bambu Lab P1S"
    assert machine["nozzle_type"] == ["stainless_steel", "stainless_steel"]
    assert machine["scan_first_layer"] == "0"
    assert machine["support_chamber_temp_control"] == "0"
    assert machine["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert "inherits" not in machine
    text = json.dumps(machine)
    assert "machine: P1S" in text
    assert "machine: X1" not in text
    for code in ("M977", "M973", "M972", "M141", "M191"):
        assert code not in text
    provenance = machine["materialize_provenance"]
    assert isinstance(provenance, str)
    assert "OrcaSlicer 2.4.2" in provenance
    assert 'source preset "Bambu Lab P1S 0.4 nozzle"' in provenance
    assert machine["default_print_profile"] == "0.20mm Standard @BBL X1C"
    assert machine != x1c
    assert x1c["scan_first_layer"] == "1"
    assert "hardened_steel" in x1c["nozzle_type"]


def test_p1s_reuses_official_process_and_adds_structural_and_generic_pla(monkeypatch):
    monkeypatch.delenv("MATERIALIZE_PROCESS", raising=False)
    monkeypatch.delenv("MATERIALIZE_FILAMENT", raising=False)
    monkeypatch.delenv("MATERIALIZE_ORCA_PROCESS", raising=False)
    monkeypatch.delenv("MATERIALIZE_ORCA_FILAMENT", raising=False)
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    paths = profile_paths(PROFILES)
    monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
    x1c_paths = profile_paths(PROFILES)
    assert paths["process"] == x1c_paths["process"]
    assert paths["filament"] == x1c_paths["filament"]
    assert paths["machine"].name == "Bambu Lab P1S 0.4 nozzle.json"
    standard = _load(paths["process"])
    assert "Bambu Lab P1S 0.4 nozzle" in standard["compatible_printers"]
    basic = _load(paths["filament"])
    assert "Bambu Lab P1S 0.4 nozzle" in basic["compatible_printers"]

    structural = _load(PROFILES / "process" / "0.20mm Structural @BBL P1S.json")
    assert structural["wall_loops"] == "6"
    assert structural["top_shell_layers"] == "6"
    assert structural["top_shell_thickness"] == "1.2"
    assert structural["bottom_shell_layers"] == "6"
    assert structural["bottom_shell_thickness"] == "1.2"
    assert structural["sparse_infill_density"] == "50%"
    assert structural["sparse_infill_pattern"] == "gyroid"
    assert structural["skeleton_infill_density"] == "50%"
    assert structural["skin_infill_density"] == "50%"
    assert structural["only_one_wall_top"] == "0"
    assert structural["compatible_printers"] == ["Bambu Lab P1S 0.4 nozzle", ""]
    assert "OrcaSlicer 2.4.2" in structural["materialize_provenance"]
    assert "0.20mm Standard @BBL X1C" in structural["materialize_provenance"]
    assert structural["name"] == "0.20mm Structural @BBL P1S"

    generic = _load(PROFILES / "filament" / "Generic PLA.json")
    assert generic["filament_density"] == ["1.24"]
    assert "Bambu Lab P1S 0.4 nozzle" in generic["compatible_printers"]
    assert "" in generic["compatible_printers"]
    blob = json.dumps(generic)
    assert "M141" not in blob
    assert "M142" not in blob
    assert "OrcaSlicer 2.4.2" in generic["materialize_provenance"]
    assert 'source preset "Generic PLA"' in generic["materialize_provenance"]


def test_profile_resolution_and_printer_key(monkeypatch):
    for name in (
        "MATERIALIZE_PROCESS",
        "MATERIALIZE_FILAMENT",
        "MATERIALIZE_ORCA_MACHINE",
        "MATERIALIZE_ORCA_PROCESS",
        "MATERIALIZE_ORCA_FILAMENT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    spec = PrintSpec(process="structural", filament="generic-pla")
    names = resolve_profile_names(spec)
    assert names["machine"] == "Bambu Lab P1S 0.4 nozzle"
    assert names["process"] == "0.20mm Structural @BBL P1S"
    assert names["filament"] == "Generic PLA"
    assert printer_key(names) == "p1s"

    monkeypatch.setenv("MATERIALIZE_PROCESS", "standard")
    monkeypatch.setenv("MATERIALIZE_FILAMENT", "bambulab-pla-basic")
    names = resolve_profile_names(spec)
    assert names["process"] == "0.20mm Standard @BBL X1C"
    assert names["filament"] == "Bambu PLA Basic @BBL X1C"
    assert printer_key(names) == "p1s"

    monkeypatch.setenv("MATERIALIZE_ORCA_PROCESS", "some other process")
    names = resolve_profile_names(spec)
    assert names["process"] == "some other process"
    assert printer_key(names) != "p1s"

    monkeypatch.delenv("MATERIALIZE_ORCA_PROCESS")
    monkeypatch.setenv("MATERIALIZE_PROCESS", "strength")
    with pytest.raises(FileNotFoundError, match="unknown process"):
        resolve_profile_names(None)


def test_p1s_header_matches_the_preset():
    machine = "Bambu Lab P1S 0.4 nozzle"
    assert _header_agrees("Bambu Lab P1S", "p1s", machine)
    assert not _header_agrees("Bambu Lab X1 Carbon", "p1s", machine)
    assert not _header_agrees("Bambu Lab A1", "p1s", machine)


def test_heatset_build_writes_print_json_and_a_modifier_project(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    job = tmp_path / "heatset"
    assert main(["build", str(HEATSET), "--out", str(job)]) == 0
    spec = load_print_json(job / "print.json")
    assert spec is not None
    assert spec.process == "structural"
    assert spec.bosses[0].name == "m3"
    assert spec.bosses[0].diameter == 4.0
    assert spec.bosses[0].depth == 5.0
    assert spec.bosses[0].margin == 2.0
    assert spec.bbox_min[2] == pytest.approx(0.0, abs=0.05)
    assert spec.bbox_max[0] == pytest.approx(24.0, abs=0.05)
    region = solid_cylinder(spec.bosses[0])
    assert region.radius == pytest.approx(4.0)
    assert region.length == pytest.approx(9.0)
    assert region.start[2] == pytest.approx(10.0)

    with zipfile.ZipFile(job / "model.3mf") as archive:
        cad = archive.read("3D/3dmodel.model").decode()
    assert "modifier" not in cad
    assert "<component " not in cad

    from materialize.modifiers import write_project_3mf

    project = tmp_path / "project.3mf"
    write_project_3mf(job / "model.3mf", project, spec.bosses, part_name="heatset_boss")
    with zipfile.ZipFile(project) as archive:
        model = archive.read("3D/3dmodel.model").decode()
        settings = archive.read("Metadata/model_settings.config").decode()
    root = ET.fromstring(model)
    build_ids = [item.attrib["objectid"] for item in root.iter(f"{NS}item")]
    assert build_ids == ["1"]
    components = [item.attrib["objectid"] for item in root.iter(f"{NS}component")]
    assert components == ["2", "3"]
    assert 'subtype="modifier_part"' in settings
    assert 'subtype="normal_part"' in settings
    assert 'key="sparse_infill_density" value="100%"' in settings
    assert 'key="sparse_infill_pattern" value="rectilinear"' in settings
    # radius 4 mm / 0.32 mm per perimeter, plus two spare loops
    assert 'key="wall_loops" value="15"' in settings


def _gcode(body: str, center: tuple[float, float] | None = None) -> str:
    lines = ["G90", "M83"]
    if center is not None:
        lines.insert(0, f"EXCLUDE_OBJECT_DEFINE NAME=heatset_boss CENTER={center[0]},{center[1]}")
    return "\n".join(lines) + "\n" + body


def _placed(bosses=(M3,)) -> PrintSpec:
    return normalize_spec(
        PrintSpec(
            bosses=tuple(bosses),
            bbox_min=(0.0, 0.0, 0.0),
            bbox_max=(24.0, 16.0, 8.0),
        )
    )


def test_boss_gcode_passes_when_the_interior_is_solid():
    text = _gcode(
        "\n".join(
            [
                ";TYPE:Internal solid infill",
                "G1 X8 Y8 Z4 E0.20",
                "G1 X8.4 Y8 Z4 E0.02",
                "G0 X20 Y14 Z1",
                ";TYPE:Sparse infill",
                "G1 X22 Y14 Z1 E0.20",
                ";TYPE:Inner wall",
                "G1 X8 Y9 Z4 E0.10",
                "G2 X8 Y7 I0 J-1 E0.20",
            ]
        )
    )
    report = verify_gcode(text, _placed())
    assert report["passed"] is True
    assert report["bosses"][0]["sparse"] == 0
    assert report["bosses"][0]["solid"] > 0


def test_feature_comments_and_plate_bbox_place_the_boss(tmp_path):
    text = _gcode(
        "\n".join(
            [
                "; FEATURE: Internal solid infill",
                "G1 X124 Y128 Z4 E.02000",
                "G1 X124.3 Y128 Z4 E.01000",
                "G0 X8 Y8 Z4",
                "; FEATURE: Sparse infill",
                "G1 X10 Y8 Z4 E.02000",
            ]
        )
    )
    job = tmp_path / "job"
    job.mkdir()
    from materialize.print_spec import write_print_json

    write_print_json(job / "print.json", _placed())
    gcode = job / "job.gcode.3mf"
    plate = {
        "bbox_objects": [
            {"name": "heatset_boss", "bbox": [116.0, 120.0, 140.0, 136.0], "id": 1}
        ]
    }
    with zipfile.ZipFile(gcode, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", text)
        archive.writestr("Metadata/plate_1.json", json.dumps(plate))
    report = verify_job(job, gcode=gcode)
    assert report["passed"] is True
    assert report["placement_mm"][0] == pytest.approx(116.0)
    assert report["placement_mm"][1] == pytest.approx(120.0)
    assert report["bosses"][0]["sparse"] == 0


def test_primes_and_acceleration_commands_are_not_infill():
    text = _gcode(
        "\n".join(
            [
                "M201 X20000 Y20000 Z500 E5000",
                ";TYPE:Sparse infill",
                "G1 X8 Y8 Z4",
                "G1 E.8",
                ";TYPE:Internal solid infill",
                "G1 X8.4 Y8 Z4 E0.20",
            ]
        )
    )
    report = verify_gcode(text, _placed())
    assert report["passed"] is True
    assert report["bosses"][0]["sparse"] == 0
    assert report["bosses"][0]["other"] == 0


def test_boss_gcode_fails_on_sparse_infill_and_on_an_empty_region():
    sparse = verify_gcode(_gcode(";TYPE:Sparse infill\nG1 X8 Y8 Z4 E0.20\n"), _placed())
    assert sparse["passed"] is False
    assert sparse["bosses"][0]["pass"] is False
    assert sparse["bosses"][0]["sparse"] > 0
    empty = verify_gcode(_gcode(";TYPE:Internal solid infill\nG0 X8 Y8 Z4\n"), _placed())
    assert empty["passed"] is False
    assert empty["bosses"][0]["solid"] == 0
    assert "no solid" in empty["bosses"][0]["reason"]


def test_boss_check_follows_exclude_object_placement():
    # Bed center (100, 80) minus the part center (12, 8) shifts the boss to (96, 80).
    text = _gcode(
        "\n".join(
            [
                ";TYPE:Internal solid infill",
                "G1 X96 Y80 Z4 E0.20",
                "G1 X96.3 Y80 Z4 E0.02",
                "G0 X8 Y8 Z4",
                ";TYPE:Sparse infill",
                "G1 X10 Y8 Z4 E0.20",
            ]
        ),
        center=(100.0, 80.0),
    )
    report = verify_gcode(text, _placed())
    assert report["passed"] is True
    assert report["placement_mm"][0] == pytest.approx(88.0)
    assert report["placement_mm"][1] == pytest.approx(72.0)


def test_boss_report_is_per_boss_and_reads_a_3mf(tmp_path):
    other = InsertBoss("side", (18.0, 8.0, 8.0), (0.0, 0.0, -1.0), 4.0, 5.8, 2.0)
    text = _gcode(
        "\n".join(
            [
                ";TYPE:Internal solid infill",
                "G1 X8 Y8 Z4 E0.20",
                "G0 X18 Y8 Z4",
                ";TYPE:Sparse infill",
                "G1 X18.2 Y8 Z4 E0.20",
            ]
        )
    )
    report = verify_gcode(text, _placed((M3, other)))
    assert report["passed"] is False
    by_name = {item["name"]: item for item in report["bosses"]}
    assert by_name["m3"]["pass"] is True
    assert by_name["side"]["pass"] is False
    assert by_name["side"]["sparse"] > 0

    job = tmp_path / "job"
    job.mkdir()
    from materialize.print_spec import write_print_json

    write_print_json(job / "print.json", _placed())
    gcode = tmp_path / "plate.gcode.3mf"
    with zipfile.ZipFile(gcode, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", text)
    loaded = verify_job(job, gcode=gcode)
    assert loaded["passed"] is True
    assert loaded["bosses"][0]["name"] == "m3"


def test_verify_bosses_cli_reports_failure(tmp_path, capsys):
    job = tmp_path / "job"
    job.mkdir()
    from materialize.print_spec import write_print_json

    write_print_json(job / "print.json", _placed())
    with zipfile.ZipFile(job / "job.gcode.3mf", "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", _gcode(";TYPE:Sparse infill\nG1 X8 Y8 Z4 E0.2\n"))
    code = main(["verify-bosses", str(job)])
    payload = json.loads(capsys.readouterr().out.strip())
    assert code == 1
    assert payload["ok"] is False
    assert payload["passed"] is False
    assert payload["bosses"][0]["pass"] is False


def _fake_orca(path: Path) -> None:
    # The stand-in does not slice. The heat-set example declares a hole, so the
    # print check looks for a perimeter. Emit that loop in part coordinates.
    path.write_text(
        """#!/usr/bin/env python3
import sys
from pathlib import Path
args = sys.argv[1:]
def grab(flag):
    return args[args.index(flag) + 1]
out = Path(grab('--outputdir'))
out.mkdir(parents=True, exist_ok=True)
lines = ["G90", "M82"]
z = 3.0
e = 0.0
while z < 7.95:
    e += 0.01
    lines.append(f"G1 X10 Y8 Z{z:.4f} E{e:.4f}")
    e += 0.01
    lines.append(f"G3 X10 Y8 Z{z:.4f} I-2 J0 E{e:.4f}")
    z += 0.2
e += 0.01
lines.append(f"G1 X10 Y8 Z8 E{e:.4f}")
e += 0.01
lines.append(f"G3 X10 Y8 Z8 I-2 J0 E{e:.4f}")
(out / grab("--export-3mf")).write_text("\\n".join(lines) + "\\n")
(out / "slice_info.config").write_text("<config></config>\\n")
(out / "argv.txt").write_text("\\n".join(args) + "\\n")
""",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_slice_uses_structural_profile_and_modifier_project(tmp_path, monkeypatch):
    orca = tmp_path / "orca"
    _fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    # The stand-in is a Python script, so the ldd preflight does not apply.
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    job = tmp_path / "heatset"
    assert main(["build", str(HEATSET), "--out", str(job)]) == 0
    assert main(["approve", str(job), "design"]) == 0
    assert main(["slice", str(job)]) == 0
    from materialize import jobs

    loaded = jobs.load(job)
    assert loaded["slice"]["printer"] == "p1s"
    assert loaded["slice"]["profile_names"]["process"] == "0.20mm Structural @BBL P1S"
    assert loaded["slice"]["profile_names"]["machine"] == "Bambu Lab P1S 0.4 nozzle"
    assert loaded["slice"]["bosses"][0]["name"] == "m3"
    settings = (job / "slice_out" / "slice-input.3mf")
    with zipfile.ZipFile(settings) as archive:
        config = archive.read("Metadata/model_settings.config").decode()
    assert 'subtype="modifier_part"' in config
    assert 'value="100%"' in config
    argv = (job / "slice_out" / "argv.txt").read_text()
    assert "slice-input.3mf" in argv
    assert "0.20mm Structural @BBL P1S.json" in argv
    assert "Bambu Lab P1S 0.4 nozzle.json" in argv


def test_per_part_overrides_replace_the_process_file(tmp_path, monkeypatch):
    module = tmp_path / "part.py"
    module.write_text(
        "from build123d import Box, Pos\n"
        "from materialize.print_spec import PrintSpec\n"
        "PART_NAME = 'override_block'\n"
        "def print_spec(**_params):\n"
        "    return PrintSpec(process='structural', overrides={'wall_loops': '8', 'sparse_infill_density': '60%'})\n"
        "def make_part():\n"
        "    return Pos(5, 5, 5) * Box(10, 10, 10)\n"
    )
    orca = tmp_path / "orca"
    _fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    # The stand-in is a Python script, so the ldd preflight does not apply.
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    job = tmp_path / "job"
    assert main(["build", str(module), "--out", str(job)]) == 0
    assert main(["approve", str(job), "design"]) == 0
    assert main(["slice", str(job)]) == 0
    overridden = _load(job / "slice_out" / "process.json")
    assert overridden["wall_loops"] == "8"
    assert overridden["sparse_infill_density"] == "60%"
    assert overridden["name"] == "0.20mm Structural @BBL P1S"
    assert _load(PROFILES / "process" / "0.20mm Structural @BBL P1S.json")["wall_loops"] == "6"
    argv = (job / "slice_out" / "argv.txt").read_text()
    assert "process.json" in argv
    from materialize import jobs

    assert jobs.load(job)["slice"]["process_overrides"]["wall_loops"] == "8"
    assert jobs.load(job)["slice"]["printer"] == "p1s"


def test_process_env_wins_over_the_part_spec(tmp_path, monkeypatch):
    orca = tmp_path / "orca"
    _fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    # The stand-in is a Python script, so the ldd preflight does not apply.
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    monkeypatch.setenv("MATERIALIZE_PROCESS", "standard")
    job = tmp_path / "heatset"
    assert main(["build", str(HEATSET), "--out", str(job)]) == 0
    assert main(["approve", str(job), "design"]) == 0
    assert main(["slice", str(job)]) == 0
    from materialize import jobs

    assert jobs.load(job)["slice"]["profile_names"]["process"] == "0.20mm Standard @BBL X1C"
    argv = (job / "slice_out" / "argv.txt").read_text()
    assert "0.20mm Standard @BBL X1C.json" in argv


def test_unknown_process_error_text(tmp_path, monkeypatch, capsys):
    orca = tmp_path / "orca"
    _fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    # The stand-in is a Python script, so the ldd preflight does not apply.
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    monkeypatch.setenv("MATERIALIZE_PROCESS", "nope")
    job = tmp_path / "heatset"
    assert main(["build", str(HEATSET), "--out", str(job)]) == 0
    assert main(["approve", str(job), "design"]) == 0
    capsys.readouterr()
    code = main(["slice", str(job)])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 1
    assert payload["ok"] is False
    assert "unknown process" in payload["error"]


def test_invalid_boss_is_rejected():
    with pytest.raises(CommandError, match="margin"):
        normalize_spec(PrintSpec(bosses=(InsertBoss("m3", (0, 0, 0), (0, 0, -1), 4, 5, -1),)))


def _orca_binary() -> str | None:
    app = Path("/opt/orca/AppRun")
    if app.is_file():
        return str(app)
    env = os.environ.get("ORCA_SLICER", "")
    if env and Path(env).is_file():
        return env
    return None


# Capture the binary before the autouse fixture clears ORCA_SLICER.
_ORCA_BINARY = _orca_binary()


@pytest.mark.slow
@pytest.mark.skipif(_ORCA_BINARY is None, reason="OrcaSlicer is not installed")
def test_real_p1s_slice(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORCA_SLICER", _ORCA_BINARY)
    monkeypatch.setenv("ORCA_SLICER_VERSION", "2.4.2")
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_BED_TYPE", "Textured PEI Plate")
    job = tmp_path / "heatset"
    assert main(["build", str(HEATSET), "--out", str(job)]) == 0
    assert main(["approve", str(job), "design"]) == 0
    assert main(["slice", str(job)]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["printer"] == "p1s"
    assert float(payload["estimated_grams"]) > 0
    assert float(payload["estimated_seconds"]) > 0
    assert "P1S" in payload["printer_model"]
    assert (job / "job.gcode.3mf").stat().st_size > 0
    code = main(["verify-bosses", str(job)])
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0, report
    assert report["passed"] is True
    assert report["bosses"][0]["name"] == "m3"
    assert report["bosses"][0]["sparse"] == 0
    assert report["bosses"][0]["solid"] > 0


@pytest.mark.slow
@pytest.mark.skipif(_ORCA_BINARY is None, reason="OrcaSlicer is not installed")
def test_real_p1s_slice_finds_the_off_center_hole(tmp_path, monkeypatch, capsys):
    """The hole is off-center in the part. Orca recenters the mesh and the
    P1S gcode sits 2 mm below the plate bbox in Y. The check has to find the
    perimeter where the gcode actually drew it.
    """
    from collections import Counter

    from materialize.qa.gcode import arranged_placement, check_holes, parse_moves, place_feature

    monkeypatch.setenv("ORCA_SLICER", _ORCA_BINARY)
    monkeypatch.setenv("ORCA_SLICER_VERSION", "2.4.2")
    monkeypatch.setenv("MATERIALIZE_PRINTER", "p1s")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_BED_TYPE", "Textured PEI Plate")
    job = tmp_path / "heatset"
    assert main(["build", str(HEATSET), "--out", str(job)]) == 0
    assert main(["approve", str(job), "design"]) == 0
    capsys.readouterr()
    assert main(["slice", str(job)]) == 0
    gcode_path = job / "job.gcode.3mf"
    with zipfile.ZipFile(gcode_path) as archive:
        gcode = archive.read("Metadata/plate_1.gcode").decode("utf-8", "replace")
    moves = parse_moves(gcode)
    centers = Counter()
    for move in moves:
        if move.get("kind") != "arc" or not move.get("extruding"):
            continue
        radius = float(move.get("radius") or 0.0)
        if not 1.6 <= radius <= 2.6:
            continue
        centers[(round(move["x"], 1), round(move["y"], 1))] += 1
    assert centers, "the slice has no hole-sized arc"
    real = centers.most_common(1)[0][0]
    hole = {
        "x": 8.0,
        "y": 8.0,
        "radius": 2.0,
        "z0": 3.0,
        "z1": 8.0,
        "layer_height": 0.2,
    }
    placed = place_feature(hole, arranged_placement(gcode_path))
    assert placed["x"] == pytest.approx(real[0], abs=0.3)
    assert placed["y"] == pytest.approx(real[1], abs=0.3)
    assert check_holes(gcode, [hole], placement=arranged_placement(gcode_path)) == []
