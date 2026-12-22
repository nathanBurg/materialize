"""Playbook checks: bosses, keep-outs, manuals, meshes, and gcode perimeters."""

import math
from pathlib import Path

import pytest

from materialize.cli import main
from materialize.components.heat_set import INSERTS, InsertSpec, audit_boss, heat_set_boss
from materialize.errors import CommandError
from materialize.qa.assembly import check_manual, check_plates, clearance, parse_plates
from materialize.qa.gcode import check_holes
from materialize.qa.mesh import overhang_findings, prepare_print_mesh, watertight_errors, weld_mesh
from materialize.qa.run import check_path

ROOT = Path(__file__).resolve().parents[1]


def _box_faces():
    """A closed cube with a private vertex copy on every corner of every triangle."""
    corners = [
        (0, 0, 0),
        (10, 0, 0),
        (10, 10, 0),
        (0, 10, 0),
        (0, 0, 10),
        (10, 0, 10),
        (10, 10, 10),
        (0, 10, 10),
    ]
    quads = [
        (0, 1, 2, 3),
        (4, 5, 6, 7),
        (0, 1, 5, 4),
        (1, 2, 6, 5),
        (2, 3, 7, 6),
        (3, 0, 4, 7),
    ]
    points = []
    faces = []
    for a, b, c, d in quads:
        base = len(points)
        points.extend(corners[i] for i in (a, b, c, d))
        faces.append((base, base + 1, base + 2))
        faces.append((base, base + 2, base + 3))
    return points, faces


def _down_quad(x0, y0, x1, y1, z):
    points = [(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)]
    # Clockwise from above so the normal points down.
    return points, [(0, 3, 2), (0, 2, 1)]


def test_heat_set_spec_rejects_a_thin_wall_factor():
    with pytest.raises(CommandError):
        InsertSpec(thread="M3", od_mm=5, length_mm=4, hole_diameter_mm=4, wall_factor=1.0)


def test_heat_set_boss_matches_the_spec_and_a_thin_boss_fails():
    spec = INSERTS["M3"]
    assert audit_boss(heat_set_boss(spec), spec) == []
    from build123d import Cylinder, Pos

    thin = Pos(0, 0, 3) * Cylinder(2.4, 6) - Pos(0, 0, 2) * Cylinder(2, 4)
    assert any("wall" in message for message in audit_boss(thin, spec))


def test_check_heat_set_example():
    result = check_path(ROOT / "examples" / "heat_set_boss" / "part.py")
    assert result["ok"] is True
    assert result["findings"] == []


def test_clearance_requires_keepouts_for_purchased_parts():
    from build123d import Box, Pos

    part = Box(10, 10, 10)
    part.label = "bracket"
    assert clearance([part], [], ["camera"])[0]["check"] == "keepout"
    keepout = Pos(0, 0, 0) * Box(4, 4, 4)
    keepout.label = "camera"
    hits = clearance([part], [keepout], ["camera"])
    assert hits and hits[0]["check"] == "interference"
    clear = Pos(30, 0, 0) * Box(4, 4, 4)
    clear.label = "camera"
    assert clearance([part], [clear], ["camera"]) == []
    bearing = Pos(50, 0, 0) * Box(4, 4, 4)
    bearing.label = "bearing"
    named = clearance([part], [clear], ["camera", "bearing"])
    assert any(item["check"] == "keepout" and "bearing" in item["message"] for item in named)
    both = Pos(50, 0, 0) * Box(4, 4, 4)
    both.label = "bearing"
    assert clearance([part], [clear, both], ["camera", "bearing"]) == []


def test_bom_table_is_not_parsed_as_plates():
    rows = parse_plates(
        "\n".join(
            [
                "| Part | Qty | Note |",
                "| --- | --- | --- |",
                "| screw | 4 | m3 |",
                "",
                "| Plate | Assembly | Parts |",
                "| --- | --- | --- |",
                "| 01 | rig | clip |",
            ]
        )
    )
    assert rows == [{"plate": "01", "assembly": "rig", "parts": ["clip"]}]


def test_declared_through_hole_is_not_a_heat_set_cavity(tmp_path):
    module = tmp_path / "plain.py"
    module.write_text(
        "\n".join(
            [
                "from build123d import Box, Cylinder, Pos",
                "HOLES = [{'x': 0, 'y': 0, 'radius': 2.0, 'z0': 0, 'z1': 5, 'kind': 'hole'}]",
                "def make_part():",
                "    return Box(20, 20, 5) - Pos(0, 0, 0) * Cylinder(2.0, 12)",
                "",
            ]
        ),
        encoding="utf-8",
    )
    result = check_path(module)
    assert not any("heat-set" in item["message"] for item in result["findings"])


def test_blind_plain_hole_declared_as_a_hole_is_not_a_heat_set(tmp_path):
    module = tmp_path / "blind.py"
    module.write_text(
        "\n".join(
            [
                "from build123d import Box, Cylinder, Pos",
                "HOLES = [{'x': 0, 'y': 0, 'radius': 2.0, 'z0': 1, 'z1': 5, 'kind': 'hole'}]",
                "def make_part():",
                "    return Pos(0, 0, 2.5) * Box(20, 20, 5) - Pos(0, 0, 3) * Cylinder(2.0, 4)",
                "",
            ]
        ),
        encoding="utf-8",
    )
    result = check_path(module)
    assert not any("heat-set" in item["message"] for item in result["findings"])


def test_manual_without_part_names_fails(tmp_path):
    module = tmp_path / "manual.py"
    module.write_text(
        'MANUAL = "| Plate | Assembly | Parts |\\n| --- | --- | --- |\\n| 01 | rig | clip |\\n\\n### 1. Clip\\nSeat the clip.\\n"\n',
        encoding="utf-8",
    )
    result = check_path(module)
    assert result["ok"] is False
    assert any(item["message"] == "PART_NAMES is empty" for item in result["findings"])


def test_each_part_on_a_plate_uses_its_own_offset(tmp_path):
    import json
    import zipfile

    from materialize.qa.gcode import arranged_placement, place_feature

    model = """<?xml version="1.0"?>
<model unit="millimeter"><resources>
  <object id="1" type="model"><mesh><vertices>
    <vertex x="0" y="0" z="0"/><vertex x="10" y="10" z="5"/>
  </vertices></mesh></object>
  <object id="2" type="model"><mesh><vertices>
    <vertex x="0" y="0" z="0"/><vertex x="10" y="10" z="5"/>
  </vertices></mesh></object>
</resources></model>
"""
    settings = """<?xml version="1.0"?>
<config>
  <object id="1"><part id="1" subtype="normal_part">
    <metadata key="source_offset_x" value="0"/>
    <metadata key="source_offset_y" value="0"/>
    <metadata key="source_offset_z" value="0"/>
  </part></object>
  <object id="2"><part id="2" subtype="normal_part">
    <metadata key="source_offset_x" value="30"/>
    <metadata key="source_offset_y" value="0"/>
    <metadata key="source_offset_z" value="0"/>
  </part></object>
</config>
"""
    plate = {
        "bbox_objects": [
            {"bbox": [100.0, 100.0, 110.0, 110.0]},
            {"bbox": [200.0, 100.0, 210.0, 110.0]},
        ]
    }
    path = tmp_path / "plate.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("3D/3dmodel.model", model)
        archive.writestr("Metadata/model_settings.config", settings)
        archive.writestr("Metadata/plate_1.json", json.dumps(plate))
        archive.writestr("Metadata/plate_1.gcode", "; extruder_offset = 0x0\n")
    placement = arranged_placement(path)
    first = place_feature({"x": 2, "y": 2, "z": 1}, placement)
    second = place_feature({"x": 32, "y": 2, "z": 1}, placement)
    assert first["x"] == pytest.approx(102)
    assert first["y"] == pytest.approx(102)
    assert second["x"] == pytest.approx(202)
    assert second["y"] == pytest.approx(102)


def test_part_modeled_above_the_bed_is_not_an_overhang(tmp_path):
    module = tmp_path / "raised.py"
    module.write_text(
        "from build123d import Box, Pos\n"
        "def make_part():\n"
        "    return Pos(0, 0, 10) * Box(12, 12, 2)\n",
        encoding="utf-8",
    )
    result = check_path(module)
    assert not any(item["check"] == "overhang" for item in result["findings"])


def test_plates_reject_a_mixed_assembly_and_the_manual_must_cover_cad():
    rows = parse_plates(
        "| Plate | Assembly | Parts |\n| --- | --- | --- |\n| 01 | carriage | wheel, axle |\n| 01 | base | foot |\n"
    )
    assert any(item["check"] == "plates" for item in check_plates(rows))
    manual = """
### 1. Wheel

- parts: wheel
- fasteners: none
- tools: none
- glue: none
- inserts: none
- new: wheel
- insertion: +Z
- reachable: no
"""
    findings = check_manual(manual, ["wheel", "axle"])
    assert any("axle" in item["message"] for item in findings)
    assert any("reachable" in item["message"] or "cannot be assembled" in item["message"] for item in findings)


def test_unwelded_cube_becomes_one_watertight_body_and_an_open_mesh_fails():
    points, faces = _box_faces()
    assert watertight_errors(points, faces)
    welded, welded_faces = weld_mesh(points, faces)
    assert watertight_errors(welded, welded_faces) == []
    prepared, _ = prepare_print_mesh(points, faces)
    assert len(prepared) < len(points)
    open_faces = faces[:-1]
    with pytest.raises(CommandError):
        prepare_print_mesh(points, open_faces)


def test_overhang_scan_flags_floating_features_and_ceilings_with_holes():
    bed, bed_faces = _down_quad(0, 0, 10, 10, 0)
    assert overhang_findings(bed, bed_faces) == []
    # The whole part sits above z=0, so it is dropped onto the bed.
    assert overhang_findings(*_down_quad(0, 0, 12, 12, 8)) == []
    low, low_faces = _down_quad(0, 0, 10, 10, 0)
    high, high_faces = _down_quad(1, 1, 6, 6, 8)
    floating = low + high
    floating_faces = list(low_faces) + [(a + 4, b + 4, c + 4) for a, b, c in high_faces]
    floating_hits = overhang_findings(floating, floating_faces)
    assert any(item["check"] == "overhang" for item in floating_hits)
    # A lone face is the part bottom once the part is dropped onto the bed.
    assert overhang_findings(*_down_quad(0, 0, 20, 4, 6)) == []
    assert overhang_findings(*_span_mesh(left=True, right=True)) == []
    assert any(item["check"] == "overhang" for item in overhang_findings(*_span_mesh(left=True, right=False)))
    ceiling = _ceiling_with_hole()
    hits = overhang_findings(*ceiling)
    assert any(item["check"] == "ceiling" for item in hits)


def test_gcode_hole_arc_polyline_fill_and_unexpected_solid():
    arc = "G90\nG1 X10 Y0 Z1 E0.1\nG2 X10 Y0 I-10 J0 E1.2\n"
    hole = {"x": 0, "y": 0, "radius": 10, "z": 1}
    assert check_holes(arc, [hole]) == []
    lines = ["G90", "G1 Z1"]
    extrusion = 0.1
    for index in range(16):
        angle = 2 * math.pi * index / 16
        extrusion += 0.2
        lines.append(
            f"G1 X{10 * math.cos(angle):.4f} Y{10 * math.sin(angle):.4f} E{extrusion:.4f}"
        )
    assert check_holes("\n".join(lines), [hole]) == []
    filled = "G90\nG1 Z1 E0.1\nG1 X-4 Y0 E0.2\nG1 X4 Y0 E0.3\nG1 X0 Y-4 E0.4\nG1 X0 Y4 E0.5\n"
    assert check_holes(filled, [hole])[0]["check"] == "hole_perimeter"
    assert check_holes(arc, [], [hole])[0]["check"] == "missing_solid"
    bare = "G90\nG1 X10 Y0 Z1\nG2 X10 Y0 I-10 J0\n"
    assert check_holes(bare, [hole])[0]["check"] == "hole_perimeter"
    end_x = 10 * math.cos(math.radians(20))
    end_y = 10 * math.sin(math.radians(20))
    short = f"G90\nG1 X10 Y0 Z1 E0.1\nG3 X{end_x:.4f} Y{end_y:.4f} I-10 J0 E0.4\n"
    assert check_holes(short, [hole])[0]["check"] == "hole_perimeter"
    deep = {"x": 0, "y": 0, "radius": 10, "z": 0.2, "depth": 2.0, "layer_height": 0.2}
    assert check_holes(arc, [deep])[0]["check"] == "hole_perimeter"
    layers = ["G90"]
    extrusion = 0.1
    height = 0.2
    while height <= 2.2 + 1e-6:
        layers.append(f"G1 X10 Y0 Z{height:.3f} E{extrusion:.3f}")
        extrusion += 1.0
        layers.append(f"G2 X10 Y0 Z{height:.3f} I-10 J0 E{extrusion:.3f}")
        extrusion += 0.1
        height += 0.2
    assert check_holes("\n".join(layers), [deep]) == []


def test_check_cli_fails_closed_practices(tmp_path):
    module = tmp_path / "bad.py"
    module.write_text(
        "CAD_BACKEND = 'onshape'\nPRESS_IN_PRINT = True\nGLUED_SERVICE_JOINTS = ['lid']\n",
        encoding="utf-8",
    )
    assert main(["check", str(module)]) == 1


def test_holes_use_the_arranged_bed_placement(tmp_path):
    import zipfile

    from materialize.qa.gcode import arranged_placement

    gcode = "G90\nG1 X110 Y50 Z1 E0.1\nG2 X110 Y50 I-10 J0 E1.2\n"
    model = """<?xml version="1.0"?>
<model><build>
  <item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 50 0"/>
</build></model>
"""
    path = tmp_path / "job.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("3D/3dmodel.model", model)
        archive.writestr("Metadata/plate_1.gcode", gcode)
    hole = {"x": 0, "y": 0, "radius": 10, "z": 1}
    assert check_holes(gcode, [hole])[0]["check"] == "hole_perimeter"
    placed = check_holes(gcode, [hole], placement=arranged_placement(path))
    assert placed == []


def test_leading_dot_numbers_and_off_center_hole_use_the_plate_bbox(tmp_path):
    """Orca writes E.0213 and Z.2, and recenters by the arranged bbox.

    The build-item transform puts the origin at (133, 133). The hole is
    off-center in a mesh whose min corner is (0, 0, 2.5). The plate bbox
    is [113, 109, 133, 133], so the hole lands at (123, 121) on the bed
    and Z drops by 2.5 mm. A loop drawn at the transform origin does not count.
    """
    import json
    import zipfile

    from materialize.qa.gcode import arranged_placement, parse_moves

    moves = parse_moves("G1 X1 Y2 Z.2 E.0213\n")
    assert moves[0]["z"] == pytest.approx(0.2)
    assert moves[0]["extruding"] is True
    gcode = "G90\nG1 X133 Y121 Z.2 E.0213\nG2 X133 Y121 I-10 J0 E1.2\n"
    model = """<?xml version="1.0"?>
<model unit="millimeter">
  <resources><object id="1" type="model"><mesh><vertices>
    <vertex x="0" y="0" z="2.5"/>
    <vertex x="20" y="24" z="2.5"/>
    <vertex x="20" y="0" z="8"/>
  </vertices></mesh></object></resources>
  <build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 133 133 0"/></build>
</model>
"""
    plate = {"bbox_objects": [{"name": "off_center", "bbox": [113.0, 109.0, 133.0, 133.0]}]}
    path = tmp_path / "job.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("3D/3dmodel.model", model)
        archive.writestr("Metadata/plate_1.gcode", gcode)
        archive.writestr("Metadata/plate_1.json", json.dumps(plate))
    hole = {"x": 10.0, "y": 12.0, "radius": 10.0, "z": 2.5}
    placement = arranged_placement(path)
    assert placement["offset"][0] == pytest.approx(113.0)
    assert placement["offset"][1] == pytest.approx(109.0)
    assert placement["offset"][2] == pytest.approx(-2.5)
    assert check_holes(gcode, [hole], placement=placement) == []
    assert check_holes(gcode, [hole])[0]["check"] == "hole_perimeter"


def test_missing_insert_declaration_is_a_failure(tmp_path):
    module = tmp_path / "bare.py"
    module.write_text(
        "from build123d import Box, Pos\n"
        "from materialize.print_spec import InsertBoss, PrintSpec\n"
        "def print_spec():\n"
        "    return PrintSpec(bosses=(InsertBoss('m3', (8, 8, 8), (0, 0, -1), 4, 5, 2),))\n"
        "def make_part():\n"
        "    return Pos(12, 8, 4) * Box(24, 16, 8)\n",
        encoding="utf-8",
    )
    result = check_path(module)
    assert result["ok"] is False
    assert any("insert_bosses" in item["message"] for item in result["findings"])


def test_undeclared_heat_set_cavity_fails_and_the_example_passes(tmp_path):
    example = ROOT / "examples" / "heatset_boss" / "part.py"
    assert check_path(example)["ok"] is True
    skip = False
    kept = []
    for line in example.read_text(encoding="utf-8").splitlines():
        if line.startswith("def print_spec") or line.startswith("def insert_bosses"):
            skip = True
        elif skip and line.startswith("def "):
            skip = False
        if not skip:
            kept.append(line)
    bare = tmp_path / "part.py"
    bare.write_text("\n".join(kept) + "\n", encoding="utf-8")
    result = check_path(bare)
    assert result["ok"] is False
    assert any("undeclared M3 heat-set cavity" in item["message"] for item in result["findings"])


def test_insert_keepout_bites_its_boss_without_a_clash():
    from build123d import Box, Cylinder, Pos

    spec = INSERTS["M3"]
    boss = heat_set_boss(spec)
    boss.label = "heat_set_M3"
    insert = Pos(0, 0, spec.length_mm / 2) * Cylinder(spec.od_mm / 2, spec.length_mm)
    insert.label = "m3 insert"
    assert clearance([boss], [insert], ["m3 insert"]) == []
    stranger = Pos(spec.boss_diameter_mm / 2, 0, spec.length_mm / 2) * Box(4, 4, 4)
    stranger.label = "m3 insert"
    assert any(item["check"] == "interference" for item in clearance([boss], [stranger], ["m3 insert"]))


def test_empty_part_names_fail(tmp_path):
    module = tmp_path / "empty.py"
    module.write_text("PART_NAMES = []\n", encoding="utf-8")
    result = check_path(module)
    assert result["ok"] is False
    assert any(item["message"] == "PART_NAMES is empty" for item in result["findings"])


def test_insert_keepout_does_not_clash_with_its_owner():
    from build123d import Box

    boss = Box(10, 10, 10)
    boss.label = "clamp"
    insert = Box(4, 4, 4)
    insert.label = "m3 insert"
    insert.owner = "clamp"
    assert clearance([boss], [insert], ["m3 insert"]) == []
    stranger = Box(4, 4, 4)
    stranger.label = "m3 insert"
    assert any(item["check"] == "interference" for item in clearance([boss], [stranger], ["m3 insert"]))


def test_approval_requires_a_check_bound_to_the_hash(tmp_path):
    from materialize.jobs import approve, load

    module = tmp_path / "part.py"
    module.write_text(
        (ROOT / "examples" / "heat_set_boss" / "part.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    job = tmp_path / "boss"
    assert main(["build", str(module), "--out", str(job)]) == 0
    recorded = load(job)["check"]
    assert recorded["ok"] is True
    assert approve(job, "design")["status"] == "design_approved"
    module.write_text(module.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    with pytest.raises(CommandError, match="not bound to this module hash"):
        approve(job, "design")


def test_heat_set_audits_the_part_bore_and_the_full_wall():
    from build123d import Box, Cylinder, Pos

    spec = INSERTS["M3"]
    assert spec.boss_diameter_mm == pytest.approx(7.5)
    assert audit_boss(heat_set_boss(spec), spec) == []
    wide = Pos(0, 0, 4) * Cylinder(spec.boss_diameter_mm / 2, 8) - Pos(0, 0, 2.5) * Cylinder(3.2, 5)
    assert any("larger" in message for message in audit_boss(wide, spec))
    boss = heat_set_boss(spec)
    probe_r = spec.hole_diameter_mm / 2 + spec.wall_mm * 0.55
    notched = boss - Pos(0, probe_r, spec.length_mm / 2) * Box(1.2, 1.2, 4)
    messages = audit_boss(notched, spec)
    assert any("circumference" in message for message in messages)
    from build123d import Rot

    flipped = Pos(0, 0, spec.depth_mm + 1.5) * Rot(180, 0, 0) * boss
    assert audit_boss(flipped, spec, origin=(0, 0, spec.depth_mm + 1.5), axis=(0, 0, -1)) == []


def test_check_audits_make_part_and_runs_print_checks_by_default(tmp_path):
    cheated = tmp_path / "cheated.py"
    cheated.write_text(
        "from build123d import Box\n"
        "from materialize.components.heat_set import INSERTS, heat_set_boss\n"
        "SPEC = INSERTS['M3']\n"
        "def make_part():\n"
        "    return Box(8, 8, 8)\n"
        "def insert_bosses():\n"
        "    return [{'spec': SPEC, 'solid': heat_set_boss(SPEC)}]\n",
        encoding="utf-8",
    )
    cheated_result = check_path(cheated)
    assert cheated_result["ok"] is False
    assert any(item["check"] == "heat_set" for item in cheated_result["findings"])

    floating = tmp_path / "floating.py"
    floating.write_text(
        "from build123d import Box, Pos\n"
        "def make_part():\n"
        "    return Box(20, 20, 2) + Pos(0, 0, 12) * Box(4, 4, 2)\n",
        encoding="utf-8",
    )
    floating_result = check_path(floating)
    assert any(item["check"] == "overhang" for item in floating_result["findings"])

    blank = tmp_path / "blank.py"
    blank.write_text(
        "from build123d import Box, Pos\n"
        "CHECK_OPT_OUT = {'print': '   '}\n"
        "def make_part():\n"
        "    return Box(20, 20, 2) + Pos(0, 0, 12) * Box(4, 4, 2)\n",
        encoding="utf-8",
    )
    assert any(item["check"] == "overhang" for item in check_path(blank)["findings"])

    opted = tmp_path / "opted.py"
    opted.write_text(
        "from build123d import Box, Pos\n"
        "CHECK_OPT_OUT = {'print': 'fixture is not in print orientation'}\n"
        "def make_part():\n"
        "    return Box(20, 20, 2) + Pos(0, 0, 12) * Box(4, 4, 2)\n",
        encoding="utf-8",
    )
    opted_result = check_path(opted)
    assert not any(item["check"] == "overhang" for item in opted_result["findings"])
    assert opted_result["opt_outs"][0]["reason"] == "fixture is not in print orientation"

    cantilever = (
        "from build123d import Align, Box, Pos\n"
        "def make_part():\n"
        "    base = Box(20, 20, 8, align=(Align.CENTER, Align.CENTER, Align.MIN))\n"
        "    return base + Pos(14, 0, 7) * Box(12, 8, 2)\n"
    )
    bare = tmp_path / "cantilever.py"
    bare.write_text(cantilever, encoding="utf-8")
    bare_result = check_path(bare)
    assert any(item["check"] == "overhang" for item in bare_result["findings"])
    assert not any(item["check"] == "watertight" for item in bare_result["findings"])

    overhang_only = tmp_path / "overhang_only.py"
    overhang_only.write_text(
        "CHECK_OPT_OUT = {'overhang': 'short cantilevers are the measurement'}\n" + cantilever,
        encoding="utf-8",
    )
    overhang_result = check_path(overhang_only)
    assert overhang_result["ok"] is True
    assert not any(item["check"] == "overhang" for item in overhang_result["findings"])
    assert not any(item["check"] == "watertight" for item in overhang_result["findings"])
    assert overhang_result["opt_outs"][0]["check"] == "overhang"
    assert overhang_result["opt_outs"][0]["reason"] == "short cantilevers are the measurement"


def test_manual_follows_assembly_components(tmp_path):
    manual = tmp_path / "manual.md"
    manual.write_text(
        "| Plate | Assembly | Parts |\n"
        "| --- | --- | --- |\n"
        "| 01 | rig | left |\n"
        "\n"
        "### 1. Left\n"
        "\n"
        "- parts: left\n"
        "- fasteners: none\n"
        "- tools: none\n"
        "- glue: none\n"
        "- inserts: none\n"
        "- new: left\n"
        "- insertion: +Z\n",
        encoding="utf-8",
    )
    module = tmp_path / "assembly.py"
    module.write_text(
        "from build123d import Box, Compound\n"
        "PART_NAMES = ['left', 'not-a-child']\n"
        f"MANUAL = {str(manual)!r}\n"
        "def make_assembly():\n"
        "    left = Box(5, 5, 5)\n"
        "    left.label = 'left'\n"
        "    right = Box(5, 5, 5)\n"
        "    right.label = 'right'\n"
        "    return Compound(children=[left, right])\n",
        encoding="utf-8",
    )
    findings = check_path(module)["findings"]
    assert any("right" in item["message"] for item in findings)
    assert not any("not-a-child" in item["message"] for item in findings)


def _span_mesh(left: bool, right: bool):
    points = [(0, 0, 6), (20, 0, 6), (20, 4, 6), (0, 4, 6)]
    faces = [(0, 3, 2), (0, 2, 1)]

    def pier(x):
        base = len(points)
        points.extend([(x, 0, 6), (x, 4, 6), (x, 4, 0), (x, 0, 0)])
        faces.append((base, base + 1, base + 2))
        faces.append((base, base + 2, base + 3))

    if left:
        pier(0)
    if right:
        pier(20)
    return points, faces


def _ceiling_with_hole():
    outer = [(0, 0, 10), (30, 0, 10), (30, 30, 10), (0, 30, 10)]
    inner = [(10, 10, 10), (20, 10, 10), (20, 20, 10), (10, 20, 10)]
    points = outer + inner
    # Downward winding, two boundary loops.
    faces = [
        (0, 4, 5),
        (0, 5, 1),
        (1, 5, 6),
        (1, 6, 2),
        (2, 6, 7),
        (2, 7, 3),
        (3, 7, 4),
        (3, 4, 0),
    ]
    return points, faces
