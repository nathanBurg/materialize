"""Machining bundles: STEP and DXF round-trips, the manifest, and warnings."""

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import ezdxf
import pytest
from build123d import (
    Axis,
    Box,
    BuildPart,
    BuildSketch,
    Cylinder,
    Face,
    Pos,
    SlotCenterToCenter,
    extrude,
    fillet,
    import_step,
)
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
from OCP.Geom import Geom_CylindricalSurface, Geom_RectangularTrimmedSurface
from OCP.gp import gp_Ax3, gp_Dir, gp_Pnt
from ezdxf.math import bulge_to_arc

from materialize.cli import main
from materialize.manufacture import (
    ManufactureError,
    ProcessSpec,
    ThreadSpec,
    export_bundle,
    validate_manifest,
)
from materialize.manufacture.checks import cylinder_radius
from materialize.manufacture.rules import load_rules
from materialize.manufacture.step_export import ap242_supported
from materialize.storage import LocalStore

ROOT = Path(__file__).resolve().parents[1]
FRAME = ROOT / "examples" / "frame_plate" / "part.py"
OPTICS = ROOT / "examples" / "optics_mount" / "part.py"
WHEN = datetime(2026, 11, 10, tzinfo=timezone.utc)


def _plate(material_thickness=3.0):
    return ProcessSpec(
        process="plate_cutting",
        material="6061-T6 aluminum",
        stock_thickness_mm=material_thickness,
        finish="deburred",
        design_id="plate",
        design_version="1",
    )


def _mill(thickness=6.0):
    return ProcessSpec(
        process="cnc_milling",
        material="6061-T6 aluminum",
        stock_thickness_mm=thickness,
        finish="as_machined",
        design_id="mill",
        design_version="1",
    )


def _box(shape):
    box = shape.bounding_box()
    return (box.min.X, box.min.Y, box.min.Z, box.max.X, box.max.Y, box.max.Z)


def _load(path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("example_part", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frame_plate_dxf_round_trip(tmp_path):
    module = _load(FRAME)
    part = module.make_part()
    bundle = export_bundle(
        part, module.process_spec(), tmp_path / "a", source_git_sha="abc123", generated_at=WHEN
    )
    again = export_bundle(
        part, module.process_spec(), tmp_path / "b", source_git_sha="abc123", generated_at=WHEN
    )
    assert bundle.geometry_path.read_bytes() == again.geometry_path.read_bytes()
    assert bundle.manifest_path.read_bytes() == again.manifest_path.read_bytes()
    assert bundle.warnings == ()

    document = ezdxf.readfile(bundle.geometry_path)
    assert document.header["$INSUNITS"] == 4
    assert document.header["$MEASUREMENT"] == 1
    entities = list(document.modelspace())
    polylines = [entity for entity in entities if entity.dxftype() == "LWPOLYLINE"]
    circles = [entity for entity in entities if entity.dxftype() == "CIRCLE"]
    assert all(entity.closed for entity in polylines)
    assert len(circles) == 4
    diameters = sorted(entity.dxf.radius * 2 for entity in circles)
    assert diameters == pytest.approx([3.4, 3.4, 3.4, 3.4])
    centers = {(round(entity.dxf.center[0], 3), round(entity.dxf.center[1], 3)) for entity in circles}
    assert centers == {(-34.0, -14.0), (-34.0, 14.0), (34.0, -14.0), (34.0, 14.0)}
    by_layer = {}
    for entity in polylines:
        points = list(entity.get_points())
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        by_layer[entity.dxf.layer] = (max(xs) - min(xs), max(ys) - min(ys))
    assert by_layer["OUTLINE"] == pytest.approx((80, 40))
    assert by_layer["CUTOUTS"] == pytest.approx((30, 14))

    manifest = json.loads(bundle.manifest_path.read_text())
    validate_manifest(manifest)
    assert manifest["process"] == "plate_cutting"
    assert manifest["material"] == "6061-T6 aluminum"
    assert manifest["stock_thickness_mm"] == 3
    assert manifest["finish"] == "deburred"
    assert manifest["units"] == "mm"
    assert manifest["design_id"] == "frame_plate"
    assert manifest["design_version"] == "1"
    assert manifest["git_sha"] == "abc123"
    assert manifest["step_schema"] is None
    assert manifest["features"]["critical_faces"] == ["top", "bottom"]
    assert manifest["features"]["threads"] == []
    assert manifest["warnings"] == []
    digest = manifest["files"]["profile.dxf"]["sha256"]
    assert len(digest) == 64
    assert manifest["geometry"]["solids"] == 1
    assert manifest["geometry"]["volume_mm3"] == pytest.approx(part.volume, abs=1e-3)


def test_optics_mount_step_round_trip(tmp_path):
    module = _load(OPTICS)
    part = module.make_part()
    bundle = export_bundle(
        part, module.process_spec(), tmp_path / "a", source_git_sha="abc123", generated_at=WHEN
    )
    again = export_bundle(
        part, module.process_spec(), tmp_path / "b", source_git_sha="abc123", generated_at=WHEN
    )
    assert bundle.geometry_path.read_bytes() == again.geometry_path.read_bytes()
    assert bundle.warnings == ()

    text = bundle.geometry_path.read_text(encoding="latin-1")
    assert "AUTOMOTIVE_DESIGN" in text
    assert "SI_UNIT(.MILLI.,.METRE.)" in text
    assert text.count("MANIFOLD_SOLID_BREP") == 1
    assert "1970-01-01T00:00:00" in text
    assert "optics_mount 1" not in text

    loaded = import_step(bundle.geometry_path)
    assert len(list(loaded.solids())) == 1
    assert loaded.volume == pytest.approx(part.volume, rel=1e-4, abs=1e-3)
    assert _box(loaded) == pytest.approx(_box(part), abs=1e-4)

    manifest = json.loads(bundle.manifest_path.read_text())
    validate_manifest(manifest)
    assert manifest["process"] == "cnc_milling"
    assert manifest["step_schema"] == "AP214"
    assert manifest["stock_thickness_mm"] == 6
    thread = manifest["features"]["threads"][0]
    assert thread["kind"] == "tapped"
    assert thread["thread"] == "M3x0.5"
    assert thread["depth_mm"] == 4
    assert manifest["features"]["critical_faces"] == ["pocket_floor", "top"]
    assert "Pocket floor" in manifest["features"]["tolerance_notes"][0]
    assert manifest["geometry"]["bounding_box_mm"]["min"] == pytest.approx([-20, -14, 0], abs=1e-4)
    assert manifest["geometry"]["bounding_box_mm"]["max"] == pytest.approx([20, 14, 6], abs=1e-4)


def test_ap242_round_trip_when_the_writer_supports_it(tmp_path):
    if not ap242_supported():
        pytest.skip("this OCCT build does not round-trip AP242")
    part = Box(10, 20, 3)
    bundle = export_bundle(part, _mill(3), tmp_path / "out", schema="AP242", source_git_sha="abc", generated_at=WHEN)
    text = bundle.geometry_path.read_text(encoding="latin-1")
    assert "AP242_MANAGED_MODEL_BASED_3D_ENGINEERING" in text
    assert text.count("MANIFOLD_SOLID_BREP") == 1
    loaded = import_step(bundle.geometry_path)
    assert loaded.volume == pytest.approx(part.volume, rel=1e-6, abs=1e-4)
    assert _box(loaded) == pytest.approx(_box(part), abs=1e-4)
    assert bundle.manifest["step_schema"] == "AP242"


def test_plate_schema_flag_is_rejected(tmp_path):
    part = Pos(0, 0, 1.5) * Box(20, 10, 3)
    with pytest.raises(ManufactureError, match="STEP schema"):
        export_bundle(part, _plate(), tmp_path / "out", schema="AP242", source_git_sha="abc")


def test_bad_plate_warnings_do_not_fail_the_export(tmp_path):
    plate = Pos(0, 0, 1.5) * Box(30, 20, 3)
    plate -= Pos(13.5, 0, 1.5) * Cylinder(0.5, 5)
    bundle = export_bundle(plate, _plate(), tmp_path / "out", source_git_sha="abc", generated_at=WHEN)
    codes = [warning.code for warning in bundle.warnings]
    assert "plate.hole_diameter" in codes
    assert "plate.hole_to_edge" in codes
    diameter = next(warning for warning in bundle.warnings if warning.code == "plate.hole_diameter")
    assert diameter.detail["diameter_mm"] == pytest.approx(1.0)
    assert diameter.detail["limit_mm"] == pytest.approx(2.4)
    edge = next(warning for warning in bundle.warnings if warning.code == "plate.hole_to_edge")
    assert edge.detail["edge_distance_mm"] == pytest.approx(1.0)
    assert edge.detail["limit_mm"] == pytest.approx(3.0)
    validate_manifest(bundle.manifest)
    assert (tmp_path / "out" / "manufacture" / "profile.dxf").is_file()


def test_cutout_near_the_edge_warns(tmp_path):
    plate = Pos(0, 0, 1.5) * Box(40, 20, 3) - Pos(15, 0, 1.5) * Box(8, 6, 5)
    bundle = export_bundle(plate, _plate(), tmp_path / "out", source_git_sha="abc")
    assert any(warning.code == "plate.cutout_to_edge" for warning in bundle.warnings)


def test_slot_cutout_is_a_closed_contour_with_semicircle_ends(tmp_path):
    thickness = 3.0
    plate = Pos(0, 0, thickness / 2) * Box(40, 20, thickness)
    slot = (
        Pos(0, 0, thickness / 2) * Box(10, 6, thickness + 2)
        + Pos(5, 0, thickness / 2) * Cylinder(3, thickness + 2)
        + Pos(-5, 0, thickness / 2) * Cylinder(3, thickness + 2)
    )
    bundle = export_bundle(plate - slot, _plate(), tmp_path / "out", source_git_sha="abc")
    document = ezdxf.readfile(bundle.geometry_path)
    cutouts = [
        entity
        for entity in document.modelspace()
        if entity.dxftype() == "LWPOLYLINE" and entity.dxf.layer == "CUTOUTS"
    ]
    assert len(cutouts) == 1
    entity = cutouts[0]
    assert entity.closed
    points = list(entity.get_points("xyseb"))
    arcs = []
    for index, point in enumerate(points):
        bulge = point[4]
        if abs(bulge) < 1e-6:
            continue
        nxt = points[(index + 1) % len(points)]
        center, _start, _end, radius = bulge_to_arc((point[0], point[1]), (nxt[0], nxt[1]), bulge)
        arcs.append((radius, center.x, center.y))
    assert len(arcs) == 2
    assert [arc[0] for arc in arcs] == pytest.approx([3, 3])
    assert sorted(round(arc[1], 3) for arc in arcs) == [-5.0, 5.0]


def test_bad_cnc_warnings_do_not_fail_the_export(tmp_path):
    # Pocket shifted toward +X so one wall is 0.4 mm, with sharp vertical corners.
    part = Pos(0, 0, 3) * Box(20, 20, 6) - Pos(5.6, 0, 4.5) * Box(8, 8, 3)
    bundle = export_bundle(part, _mill(), tmp_path / "out", source_git_sha="abc", generated_at=WHEN)
    corners = [warning for warning in bundle.warnings if warning.code == "cnc.sharp_internal_corner"]
    walls = [warning for warning in bundle.warnings if warning.code == "cnc.thin_wall"]
    assert len(corners) == 4
    assert all(warning.detail["radius_mm"] == 0 for warning in corners)
    assert len(walls) == 1
    assert walls[0].detail["thickness_mm"] == pytest.approx(0.4)
    assert (tmp_path / "out" / "manufacture" / "model.step").is_file()
    validate_manifest(json.loads(bundle.manifest_path.read_text()))


def test_small_fillet_warns_and_a_hole_does_not(tmp_path):
    block = Pos(0, 0, 3) * Box(30, 30, 6)
    pocket = fillet((Pos(0, 0, 4.5) * Box(10, 10, 3)).edges().filter_by(Axis.Z), radius=0.4)
    part = block - pocket - Pos(10, 10, 3) * Cylinder(1.25, 8)
    bundle = export_bundle(part, _mill(), tmp_path / "out", source_git_sha="abc")
    radii = [
        warning.detail["radius_mm"]
        for warning in bundle.warnings
        if warning.code == "cnc.sharp_internal_corner"
    ]
    assert radii
    assert radii == pytest.approx([0.4] * len(radii))
    assert 1.25 not in radii


def _through_slot():
    """40x30x6 block with a through slot, 12 mm between 0.4 mm end radii."""
    with BuildPart() as slot:
        with BuildSketch():
            SlotCenterToCenter(12, 0.8)
        extrude(amount=8)
    return Pos(0, 0, 3) * Box(40, 30, 6) - slot.part


def _trimmed_cylinder_face() -> Face:
    """A cylinder OCCT stored as a trimmed surface, so Face.radius is None."""
    cylinder = Geom_CylindricalSurface(gp_Ax3(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 0.4)
    trimmed = Geom_RectangularTrimmedSurface(cylinder, 0.0, math.pi, 0.0, 6.0, True, True)
    return Face(BRepBuilderAPI_MakeFace(trimmed, 1e-7).Face())


def test_round_ended_slot_exports_step(tmp_path):
    part = _through_slot()
    bundle = export_bundle(part, _mill(), tmp_path / "out", source_git_sha="abc", generated_at=WHEN)
    assert bundle.geometry_path.is_file()
    assert not any(warning.code == "check.failed" for warning in bundle.warnings)
    loaded = import_step(bundle.geometry_path)
    assert loaded.volume == pytest.approx(part.volume, rel=1e-4, abs=1e-3)
    assert _box(loaded) == pytest.approx(_box(part), abs=1e-4)
    validate_manifest(json.loads(bundle.manifest_path.read_text()))
    radii = sorted(
        cylinder_radius(face)
        for face in part.faces()
        if face.geom_type.name == "CYLINDER"
    )
    assert radii
    assert radii == pytest.approx([0.4] * len(radii))


def test_trimmed_cylinder_radius_is_not_none():
    face = _trimmed_cylinder_face()
    assert face.radius is None
    assert cylinder_radius(face) == pytest.approx(0.4)


def test_check_failure_still_writes_the_step(tmp_path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("radius blew up")

    monkeypatch.setattr("materialize.manufacture.bundle.check_cnc", boom)
    part = Pos(0, 0, 3) * Box(10, 10, 6)
    bundle = export_bundle(part, _mill(), tmp_path / "out", source_git_sha="abc")
    assert bundle.geometry_path.is_file()
    assert [warning.code for warning in bundle.warnings] == ["check.failed"]
    assert "radius blew up" in bundle.warnings[0].message
    validate_manifest(json.loads(bundle.manifest_path.read_text()))


def test_wall_thinner_than_the_noise_floor_warns(tmp_path):
    # 0.02 mm wall on +X. The old 0.05 mm floor used to hide this.
    part = Pos(0, 0, 3) * Box(20, 20, 6) - Pos(1.99, 0, 4.5) * Box(15.98, 10, 3)
    bundle = export_bundle(part, _mill(), tmp_path / "out", source_git_sha="abc")
    thicknesses = [
        warning.detail["thickness_mm"]
        for warning in bundle.warnings
        if warning.code == "cnc.thin_wall"
    ]
    assert pytest.approx(0.02, abs=1e-3) in thicknesses
    assert bundle.geometry_path.is_file()


def test_cylindrical_thin_wall_warns(tmp_path):
    tube = Pos(0, 0, 3) * Cylinder(10, 6) - Pos(0, 0, 3) * Cylinder(9.6, 8)
    bundle = export_bundle(tube, _mill(), tmp_path / "out", source_git_sha="abc")
    assert any(
        warning.code == "cnc.thin_wall" and warning.detail["thickness_mm"] == pytest.approx(0.4, abs=1e-3)
        for warning in bundle.warnings
    )
    thick = Pos(0, 0, 3) * Cylinder(10, 6) - Pos(0, 0, 3) * Cylinder(8, 8)
    quiet = export_bundle(thick, _mill(), tmp_path / "thick", source_git_sha="abc")
    assert not any(warning.code == "cnc.thin_wall" for warning in quiet.warnings)


def test_tapped_thread_without_a_hole_warns(tmp_path):
    spec = ProcessSpec(
        process="cnc_milling",
        material="6061-T6 aluminum",
        stock_thickness_mm=6,
        finish="as_machined",
        threads=(ThreadSpec(thread="M3x0.5", depth_mm=4.0, kind="tapped"),),
        design_id="bare",
        design_version="1",
    )
    bundle = export_bundle(Pos(0, 0, 3) * Box(20, 20, 6), spec, tmp_path / "out", source_git_sha="abc")
    assert any(warning.code == "cnc.thread_without_hole" for warning in bundle.warnings)
    assert bundle.geometry_path.is_file()
    unknown = ProcessSpec(
        process="cnc_milling",
        material="6061-T6 aluminum",
        stock_thickness_mm=6,
        finish="as_machined",
        threads=(ThreadSpec(thread="1/4-20", depth_mm=4.0, kind="tapped"),),
        design_id="imperial",
        design_version="1",
    )
    imperial = export_bundle(Pos(0, 0, 3) * Box(20, 20, 6), unknown, tmp_path / "imperial", source_git_sha="abc")
    assert any(warning.code == "cnc.thread_unchecked" for warning in imperial.warnings)
    optics = _load(OPTICS)
    matched = export_bundle(
        optics.make_part(), optics.process_spec(), tmp_path / "optics", source_git_sha="abc"
    )
    assert matched.warnings == ()


def test_narrow_plate_slot_warns_and_still_exports(tmp_path):
    plate = Pos(0, 0, 1.5) * Box(40, 30, 3) - _through_slot_profile()
    bundle = export_bundle(plate, _plate(), tmp_path / "out", source_git_sha="abc")
    widths = [
        warning.detail["width_mm"]
        for warning in bundle.warnings
        if warning.code == "plate.slot_width"
    ]
    assert widths == pytest.approx([0.8])
    assert bundle.geometry_path.suffix == ".dxf"
    document = ezdxf.readfile(bundle.geometry_path)
    assert any(entity.dxftype() == "LWPOLYLINE" and entity.closed for entity in document.modelspace())


def _through_slot_profile():
    with BuildPart() as slot:
        with BuildSketch():
            SlotCenterToCenter(12, 0.8)
        extrude(amount=5)
    return slot.part


def test_part_taller_than_stock_warns(tmp_path):
    part = Pos(0, 0, 5) * Box(10, 10, 10)
    bundle = export_bundle(part, _mill(), tmp_path / "out", source_git_sha="abc")
    assert any(warning.code == "cnc.exceeds_stock" for warning in bundle.warnings)
    assert bundle.geometry_path.is_file()


def test_rules_file_changes_the_limit(tmp_path):
    rules_path = tmp_path / "rules.toml"
    rules_path.write_text(
        (ROOT / "materialize" / "manufacture" / "rules.toml").read_text().replace(
            "min_hole_diameter_mm = 1.5",
            "min_hole_diameter_mm = 5.0",
        ).replace(
            "min_internal_corner_radius_mm = 1.0",
            "min_internal_corner_radius_mm = 3.0",
        )
    )
    rules = load_rules(rules_path)
    assert rules.plate_cutting.min_hole_diameter_mm == 5
    assert rules.cnc_milling.min_internal_corner_radius_mm == 3
    frame = _load(FRAME)
    plate = export_bundle(
        frame.make_part(),
        frame.process_spec(),
        tmp_path / "plate",
        rules=rules,
        source_git_sha="abc",
    )
    assert any(warning.code == "plate.hole_diameter" for warning in plate.warnings)
    optics = _load(OPTICS)
    milled = export_bundle(
        optics.make_part(),
        optics.process_spec(),
        tmp_path / "mill",
        rules=rules,
        source_git_sha="abc",
    )
    assert any(
        warning.code == "cnc.sharp_internal_corner" and warning.detail["radius_mm"] == pytest.approx(2)
        for warning in milled.warnings
    )


def test_default_rules_match_the_packaged_file():
    rules = load_rules()
    assert rules.plate_cutting.min_hole_diameter_over_thickness == 0.8
    assert rules.cnc_milling.min_wall_thickness_mm == 1
    assert rules.cnc_milling.vertical_tolerance_deg == 5


def test_non_plate_and_multiple_solids_are_rejected(tmp_path):
    optics = _load(OPTICS).make_part()
    with pytest.raises(ManufactureError, match="not a constant-thickness extruded plate"):
        export_bundle(optics, _plate(6), tmp_path / "pocket", source_git_sha="abc")
    bent = Pos(0, 0, 1.5) * Box(30, 20, 3) + Pos(0, -8.5, 11.5) * Box(30, 3, 20)
    with pytest.raises(ManufactureError, match="Bent sheet metal is out of scope"):
        export_bundle(bent, _plate(), tmp_path / "bent", source_git_sha="abc")
    with pytest.raises(ManufactureError, match="no parallel faces"):
        export_bundle(Pos(0, 0, 1.5) * Box(20, 10, 3), _plate(6), tmp_path / "thick", source_git_sha="abc")
    two = Box(2, 2, 2) + Pos(8, 0, 0) * Box(2, 2, 2)
    with pytest.raises(ManufactureError, match="expected one solid, found 2"):
        export_bundle(two, _mill(), tmp_path / "two", source_git_sha="abc")


def test_manifest_schema_rejects_a_broken_document(tmp_path):
    module = _load(FRAME)
    bundle = export_bundle(
        module.make_part(), module.process_spec(), tmp_path / "out", source_git_sha="abc", generated_at=WHEN
    )
    manifest = json.loads(bundle.manifest_path.read_text())
    broken = dict(manifest)
    del broken["files"]
    with pytest.raises(ManufactureError, match="files"):
        validate_manifest(broken)
    broken = dict(manifest)
    broken["units"] = "inch"
    with pytest.raises(ManufactureError, match="mm"):
        validate_manifest(broken)
    broken = dict(manifest)
    broken["process"] = "turning"
    with pytest.raises(ManufactureError, match="process"):
        validate_manifest(broken)
    broken = json.loads(json.dumps(manifest))
    broken["step_schema"] = "AP214"
    with pytest.raises(ManufactureError, match="step_schema"):
        validate_manifest(broken)


def test_cli_stores_the_bundle_and_leaves_print_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("MATERIALIZE_GIT_SHA", "abc123")
    job = tmp_path / "frame_plate"
    assert main(["build", str(FRAME), "--out", str(job)]) == 0
    stl = (job / "model.stl").read_bytes()
    mesh = (job / "model.3mf").read_bytes()
    step = (job / "model.step").read_bytes()
    assert len(stl) > 0 and len(mesh) > 0 and len(step) > 0
    capsys.readouterr()
    assert main(["manufacture", str(FRAME), "--out", str(job)]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is True
    assert payload["stored"] is True
    assert payload["warnings"] == []
    assert payload["prefix"].startswith("parts/abc123/frame_plate/manufacture/")
    assert (job / "model.stl").read_bytes() == stl
    assert (job / "model.3mf").read_bytes() == mesh
    assert (job / "model.step").read_bytes() == step
    assert not (job / "manufacture" / "model.step").exists()
    store = LocalStore(tmp_path / "store")
    stored_dxf = store.get(payload["prefix"] + "/profile.dxf")
    assert stored_dxf == (job / "manufacture" / "profile.dxf").read_bytes()
    stored_manifest = json.loads(store.get(payload["prefix"] + "/manifest.json"))
    validate_manifest(stored_manifest)
    # A second run refreshes the manifest and does not reject the same geometry.
    assert main(["manufacture", str(FRAME), "--out", str(job)]) == 0

    optics = tmp_path / "optics_mount"
    assert main(["build", str(OPTICS), "--out", str(optics)]) == 0
    optics_step = (optics / "model.step").read_bytes()
    optics_stl = (optics / "model.stl").read_bytes()
    capsys.readouterr()
    assert main(["manufacture", str(OPTICS), "--out", str(optics)]) == 0
    assert (optics / "model.step").read_bytes() == optics_step
    assert (optics / "model.stl").read_bytes() == optics_stl
    assert (optics / "model.3mf").stat().st_size > 0
    assert (optics / "manufacture" / "model.step").stat().st_size > 0


def test_checked_in_evidence_matches_the_examples():
    """The bundles under docs/evidence are exports of the example parts."""
    frame = _load(FRAME)
    dxf_manifest = json.loads((ROOT / "docs" / "evidence" / "frame_plate" / "manifest.json").read_text())
    validate_manifest(dxf_manifest)
    dxf_bytes = (ROOT / "docs" / "evidence" / "frame_plate" / "profile.dxf").read_bytes()
    assert dxf_manifest["files"]["profile.dxf"]["sha256"] == hashlib.sha256(dxf_bytes).hexdigest()
    document = ezdxf.readfile(ROOT / "docs" / "evidence" / "frame_plate" / "profile.dxf")
    circles = [entity for entity in document.modelspace() if entity.dxftype() == "CIRCLE"]
    assert len(circles) == 4
    assert sorted(entity.dxf.radius * 2 for entity in circles) == pytest.approx([3.4, 3.4, 3.4, 3.4])
    assert all(entity.closed for entity in document.modelspace() if entity.dxftype() == "LWPOLYLINE")

    optics = _load(OPTICS)
    step_manifest = json.loads((ROOT / "docs" / "evidence" / "optics_mount" / "manifest.json").read_text())
    validate_manifest(step_manifest)
    step_path = ROOT / "docs" / "evidence" / "optics_mount" / "model.step"
    assert step_manifest["files"]["model.step"]["sha256"] == hashlib.sha256(step_path.read_bytes()).hexdigest()
    loaded = import_step(step_path)
    part = optics.make_part()
    assert loaded.volume == pytest.approx(part.volume, rel=1e-4, abs=1e-3)
    assert _box(loaded) == pytest.approx(_box(part), abs=1e-4)
    assert step_manifest["geometry"]["volume_mm3"] == pytest.approx(part.volume, abs=1e-3)
    assert dxf_manifest["geometry"]["volume_mm3"] == pytest.approx(frame.make_part().volume, abs=1e-3)


def test_missing_spec_is_an_error(tmp_path, capsys):
    module = tmp_path / "plain.py"
    module.write_text("from build123d import Box\nPART_NAME = 'plain'\ndef make_part():\n    return Box(4, 4, 2)\n")
    assert main(["manufacture", str(module), "--out", str(tmp_path / "out")]) == 1
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is False
    assert "process_spec" in payload["error"] or "PROCESS" in payload["error"]


def test_process_constant_fills_the_design_id(tmp_path, capsys):
    module = tmp_path / "const.py"
    module.write_text(
        "from build123d import Box, Pos\n"
        "from materialize.manufacture import ProcessSpec\n"
        "PART_NAME = 'blank'\n"
        "PROCESS = ProcessSpec(process='plate_cutting', material='6061-T6 aluminum',\n"
        "    stock_thickness_mm=3, finish='deburred', design_version='1')\n"
        "def make_part():\n"
        "    return Pos(0, 0, 1.5) * Box(20, 10, 3)\n"
    )
    assert main(["manufacture", str(module), "--out", str(tmp_path / "out")]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is True
    assert payload["design_id"] == "blank"
    manifest = json.loads((tmp_path / "out" / "manufacture" / "manifest.json").read_text())
    validate_manifest(manifest)
    assert manifest["design_id"] == "blank"
