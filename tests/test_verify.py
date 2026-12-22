"""Functional checks, including the split collar fixtures."""

import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from materialize.build import build
from materialize.cli import main
from materialize.errors import CommandError
from materialize.verify.beams import fea_cantilever, force_for_deflection, second_moment, tip_deflection
from materialize.verify.run import evaluate
from materialize.verify.spec import FunctionSpec

COLLAR = Path(__file__).resolve().parent / "fixtures" / "split_collar"
OVERBUILT = COLLAR / "overbuilt.py"
FIXED = COLLAR / "fixed.py"


def _clamp(**overrides) -> FunctionSpec:
    fields = dict(
        name="collar",
        kind="compliant_clamp",
        load_path="screw through the two tabs",
        material="pla",
        orientation="thickness in Y",
        thickness_axis="y",
        length_mm=18.0,
        width_mm=10.0,
        thickness_mm=1.6,
        gap_mm=1.2,
        count=2,
        fastener_max_force_n=300.0,
    )
    fields.update(overrides)
    return FunctionSpec(**fields)


def test_beam_fea_matches_the_closed_form():
    inertia = second_moment(10.0, 1.6)
    force = 4.0
    analytic = tip_deflection(force, 18.0, 3500.0, inertia)
    fea = fea_cantilever(18.0, 3500.0, inertia, force)
    assert analytic == pytest.approx(fea["tip_mm"], rel=0.01)
    assert fea["solver"] == "local-euler-bernoulli"


def _fea():
    """Run only when gmsh and ccx are on this machine.

    These tests are marked slow. GitHub CI skips them. Run them with
    scripts/check-local.sh, or pytest without -m, when both tools are
    installed and loadable. The skip is a machine that does not have
    them, not a permanent exclusion. check-local preflights gmsh so a
    local run cannot go green if the FEA tests would skip.
    """
    from materialize.verify.continuum import missing_backends

    missing = missing_backends()
    if missing:
        pytest.skip(
            "clamp FEA needs " + " and ".join(missing) + ". "
            "scripts/check-local.sh runs these slow tests when ccx and gmsh "
            "are installed and loadable. This skip is only for a machine that "
            "does not have them."
        )


def _solid_at(solid, x, y, z) -> bool:
    from build123d import Box, Pos

    hit = solid.intersect(Pos(x, y, z) * Box(0.6, 0.6, 0.6))
    if hit is None:
        return False
    value = getattr(hit, "volume", None)
    if isinstance(value, (int, float)):
        return float(value) > 0.01
    return sum(float(getattr(child, "volume", 0) or 0) for child in list(hit)) > 0.01


def test_printed_collar_is_the_28_mm_split_ring():
    from materialize.build import load_module

    over = load_module(OVERBUILT).make_part()
    fixed = load_module(FIXED).make_part()
    box = over.bounding_box()
    # 20 mm bore, 4 mm wall, tabs on +X. Not the 44 mm unsplit ring.
    assert box.min.X == pytest.approx(-14, abs=0.2)
    assert box.max.Y - box.min.Y == pytest.approx(28, abs=0.5)
    assert box.max.X > 20
    assert _solid_at(over, 0, 12, 0)
    assert not _solid_at(over, 0, 0, 0)
    assert not _solid_at(over, 12, 0, 0)
    assert _solid_at(over, -13.2, 0, 0)
    # The relief removes the back wall. The printed collar does not have that notch.
    assert not _solid_at(fixed, -13.2, 0, 0)
    assert _solid_at(fixed, -10.4, 0, 0)


def test_clamp_check_names_a_missing_solver(monkeypatch):
    from materialize.verify.continuum import solve_clamp

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(CommandError, match="calculix-ccx"):
        solve_clamp(object(), 3500.0)


def test_clamp_check_names_gmsh_when_native_lib_fails(monkeypatch):
    import builtins
    import sys

    from materialize.verify.continuum import solve_clamp

    monkeypatch.delitem(sys.modules, "gmsh", raising=False)
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "gmsh" or name.startswith("gmsh."):
            raise OSError("libGLU.so.1: cannot open shared object file: No such file or directory")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/ccx")
    with pytest.raises(CommandError, match=r"gmsh \(.*libGLU\.so\.1") as caught:
        solve_clamp(object(), 3500.0)
    assert "cloud solver" in str(caught.value)


def test_fea_helper_skips_when_gmsh_native_lib_fails(monkeypatch):
    from materialize.verify import continuum

    monkeypatch.setattr(
        continuum,
        "missing_backends",
        lambda: ["gmsh (libGLU.so.1: cannot open shared object file: No such file or directory)"],
    )
    with pytest.raises(pytest.skip.Exception, match=r"gmsh \(.*libGLU\.so\.1"):
        _fea()


@pytest.fixture(scope="module")
def printed_clamps():
    """One continuum pass for each printed solid, shared by the clamp tests."""
    _fea()
    from materialize.build import load_module

    over_mod = load_module(OVERBUILT)
    fixed_mod = load_module(FIXED)
    solid = over_mod.make_part()
    return {
        "over": evaluate(over_mod.FUNCTIONS[0], solid),
        "pasted": evaluate(fixed_mod.FUNCTIONS[0], solid),
        "fixed": evaluate(fixed_mod.FUNCTIONS[0], fixed_mod.make_part()),
    }


@pytest.mark.slow
def test_printed_overbuilt_clamp_is_not_a_confident_pass(printed_clamps):
    """Grip stays unverified until the printed bore and slot are measured."""
    over = printed_clamps["over"]
    assert over["ok"] is False
    assert over["grip_status"] == "unverified"
    assert any("unverified" in reason for reason in over["reasons"])
    assert over["fea"]["solver"] == "calculix-c3d10"
    assert over["fea"]["support"] == "symmetry"
    assert over["closure_force_n"] < over["preload_n"] * 0.15
    assert over["fea"]["gap_closes_before_grip"] is False
    assert over["fea"]["peak_on_support"] is False
    # The nodal corner peak is singular. The gate is the process-zone mean,
    # which stays under the allowable on this collar. The fillet does too.
    assert over["fea"]["gated_peak_mpa"] < over["allowable_mpa"]
    assert over["fea"]["gated_peak_location_mm"][0] == pytest.approx(13, abs=2)
    assert over["stress_mpa"] < over["allowable_mpa"]
    assert not any("hot spot" in reason or "process-zone" in reason for reason in over["reasons"])
    assert over["tight_case"]["gated_peak_mpa"] >= over["nominal"]["gated_peak_mpa"] * 0.90
    for case in (over["nominal"], over["worst_case"], over["tight_case"]):
        assert case["support_reaction_n"] < 0.05 * case["normal_force_n"]
    # Holding force is friction times the normal force, still far above 15 N.
    assert over["fea"]["grip_n"] == pytest.approx(over["fea"]["normal_force_n"] * 0.25, rel=0.02)
    assert over["fea"]["grip_n"] > over["required_grip_n"]
    assert over["nominal"]["tab_touch_force_n"] is None
    assert over["tolerance"]["radial_extra_mm"] == pytest.approx(0.025, abs=0.001)
    assert over["tolerance"]["radial_interference_mm"] == pytest.approx(0.025, abs=0.001)
    assert over["tolerance"]["bore_oversize_mm"] == pytest.approx(0.0, abs=0.001)
    assert "not measured" in over["tolerance"]["assumption"]
    assert "0.10" not in over["tolerance"]["assumption"]
    assert "assumption" in over["tolerance"]["assumption"]
    assert over["fea"]["bore_radius_mm"] == pytest.approx(10, abs=0.15)
    assert over["anisotropy"] == "in plane"
    assert over["precheck"]["solver"] == "local-euler-bernoulli"
    fixed = printed_clamps["fixed"]
    assert fixed["ok"] is False
    assert fixed["grip_status"] == "unverified"
    assert fixed["closure_force_n"] < over["closure_force_n"]
    assert fixed["stress_mpa"] > fixed["allowable_mpa"]
    assert any("fillet" in reason for reason in fixed["reasons"])
    assert fixed["fea"]["peak_on_support"] is False
    assert fixed["fea"]["bore_radius_mm"] == pytest.approx(10, abs=0.15)
    assert fixed["fea"]["grip_n"] > fixed["required_grip_n"]
    for case in (fixed["nominal"], fixed["worst_case"], fixed["tight_case"]):
        assert case["support_reaction_n"] < 0.05 * case["normal_force_n"]
        assert case["grip_n"] > 0
    assert fixed["fea"]["gap_closes_before_grip"] is False


@pytest.mark.slow
@pytest.mark.xfail(
    reason=(
        "The printed collar slipped instead of gripping. This elastic model, at the CAD bore "
        "and the CAD slot, still holds far more than the 15 N requirement: friction times the "
        "summed radial reaction is hundreds of newtons. The model is missing the as-printed "
        "bore, a slot that may print partly closed, screw-head friction, and PLA creep. "
        "Without those measurements the grip gate is unverified, which is not the same as "
        "showing the slip. The solid was not changed to force a failure."
    ),
    strict=True,
)
def test_printed_overbuilt_clamp_fails_the_way_the_print_did(printed_clamps):
    over = printed_clamps["over"]
    assert over["nominal"]["grip_n"] < over["required_grip_n"]


@pytest.mark.slow
def test_declared_numbers_do_not_override_the_solid(printed_clamps):
    pasted = printed_clamps["pasted"]
    real = printed_clamps["over"]
    assert pasted["closure_force_n"] == pytest.approx(real["closure_force_n"], rel=0.08)
    assert pasted["stress_mpa"] == pytest.approx(real["stress_mpa"], rel=0.08)
    assert pasted["fea"]["grip_n"] == pytest.approx(real["fea"]["grip_n"], rel=0.15)
    assert pasted["precheck"]["required_force_n"] != pytest.approx(pasted["closure_force_n"], rel=0.05)


def test_bending_across_layers_fails():
    result = evaluate(_clamp(thickness_axis="z"))
    assert result["ok"] is False
    assert any("across layers" in reason for reason in result["reasons"])


def test_flexure_snap_and_press_fit():
    hinge = evaluate(
        FunctionSpec(
            name="hinge",
            kind="flexure",
            load_path="lid weight on the living hinge",
            material="pla",
            orientation="hinge axis along X, thickness in Y",
            length_mm=20,
            width_mm=8,
            thickness_mm=1.2,
            load_n=2,
            min_deflection_mm=1,
        )
    )
    assert hinge["ok"] is True
    assert hinge["fatigue_margin"] > 1
    stiff = evaluate(
        FunctionSpec(
            name="hinge",
            kind="flexure",
            load_path="lid weight on the living hinge",
            material="pla",
            orientation="hinge axis along X, thickness in Y",
            length_mm=20,
            width_mm=8,
            thickness_mm=4,
            load_n=2,
            min_deflection_mm=1,
        )
    )
    assert stiff["ok"] is False
    snap = evaluate(
        FunctionSpec(
            name="clip",
            kind="snap_fit",
            load_path="arm deflects over the catch, then seats",
            material="pla",
            orientation="arm thickness in Y",
            length_mm=15,
            width_mm=6,
            thickness_mm=1.2,
            insertion_mm=0.8,
            retention_mm=0.4,
            retention_force_n=0.5,
        )
    )
    assert snap["ok"] is True
    deep = evaluate(
        FunctionSpec(
            name="clip",
            kind="snap_fit",
            load_path="arm deflects over the catch, then seats",
            material="pla",
            orientation="arm thickness in Y",
            length_mm=15,
            width_mm=6,
            thickness_mm=1.2,
            insertion_mm=3.0,
            retention_mm=0.4,
            retention_force_n=0.5,
        )
    )
    assert deep["ok"] is False
    bearing = evaluate(
        FunctionSpec(
            name="bearing",
            kind="press_fit",
            load_path="bearing pressed into the bore after printing",
            material="pla",
            orientation="bore axis Z",
            diameter_mm=8,
            interference_mm=0.05,
        )
    )
    assert bearing["ok"] is True
    tight = evaluate(
        FunctionSpec(
            name="bearing",
            kind="press_fit",
            load_path="bearing pressed into the bore after printing",
            material="pla",
            orientation="bore axis Z",
            diameter_mm=8,
            interference_mm=0.2,
        )
    )
    assert tight["ok"] is False


@pytest.mark.slow
def test_example_modules_and_build_report(tmp_path):
    _fea()
    assert main(["verify", str(OVERBUILT)]) == 1
    assert main(["verify", str(FIXED), "--out", str(tmp_path / "report")]) == 1
    written = json.loads((tmp_path / "report" / "verify.json").read_text())
    assert written["ok"] is False
    assert written["solver"] == "calculix-c3d10"
    assert any("fillet" in reason for reason in written["features"][0]["reasons"])
    over_out = tmp_path / "overbuilt"
    with pytest.raises(CommandError, match="unverified"):
        build(OVERBUILT, over_out, {})
    report = json.loads((over_out / "verify.json").read_text())
    assert report["ok"] is False
    fixed_out = tmp_path / "fixed"
    with pytest.raises(CommandError, match="fillet"):
        build(FIXED, fixed_out, {})
    assert json.loads((fixed_out / "verify.json").read_text())["ok"] is False


@pytest.mark.slow
def test_printed_clamp_closure_converges():
    _fea()
    from materialize.build import load_module
    from materialize.verify.continuum import convergence_study
    from materialize.verify.materials import material

    solid = load_module(OVERBUILT).make_part()
    rows = convergence_study(solid, material("pla")["modulus_mpa"], screw_hole_mm=3.2)
    assert [row["mesh_mm"] for row in rows] == [2.0, 1.4, 1.0, 0.7]
    forces = [row["closure_force_n"] for row in rows]
    assert max(forces) < min(forces) * 2
    assert all(4.0 < force < 40.0 for force in forces)
    assert all(row["fillet_stress_mpa"] < 20.0 for row in rows)
    assert all(len(row["peak_location_mm"]) == 3 for row in rows)
    assert all(row["peak_stress_mpa"] >= row["fillet_stress_mpa"] for row in rows)
    assert all(row["support_reaction_n"] < 25 for row in rows)
    # Element-id lookup of the nodal .frd reported about 6 MPa here. Node ids are under 2.
    fine = rows[1]
    assert fine["mesh_mm"] == 1.4
    assert fine["fillet_stress_mpa"] < 2.0


@pytest.mark.slow
def test_unmet_grip_requirement_fails_the_printed_collar():
    _fea()
    from dataclasses import replace

    from materialize.build import load_module

    over_mod = load_module(OVERBUILT)
    # Measured bore and slot, so the numerical grip check runs instead of unverified.
    spec = replace(
        over_mod.FUNCTIONS[0],
        required_grip_n=1.0e9,
        measured_bore_diameter_mm=20.0,
        measured_slot_gap_mm=1.2,
    )
    result = evaluate(spec, over_mod.make_part())
    assert result["ok"] is False
    assert result["grip_status"] == "verified"
    assert any("below the required" in reason for reason in result["reasons"])


@pytest.mark.slow
def test_gated_stress_converges_from_1mm_to_0_8mm():
    """The process-zone stress, not the nodal corner peak, is the gate."""
    _fea()
    from materialize.build import load_module
    from materialize.verify.continuum import convergence_study
    from materialize.verify.materials import material

    modulus = material("pla")["modulus_mpa"]
    for path in (OVERBUILT, FIXED):
        solid = load_module(path).make_part()
        rows = convergence_study(
            solid,
            modulus,
            sizes=(1.0, 0.8),
            contact=True,
            tube_od_mm=20.0,
            friction=0.25,
            screw_hole_mm=3.2,
            preload_n=333.333,
        )
        assert [row["mesh_mm"] for row in rows] == [1.0, 0.8]
        coarse, fine = rows
        assert coarse["bore_radius_mm"] == pytest.approx(10.0, abs=0.15)
        assert fine["bore_radius_mm"] == pytest.approx(10.0, abs=0.15)
        assert coarse["grip_n"] > 15
        assert fine["grip_n"] > 15
        change = abs(coarse["gated_peak_mpa"] - fine["gated_peak_mpa"])
        assert change / max(coarse["gated_peak_mpa"], fine["gated_peak_mpa"]) < 0.05
        for row in rows:
            assert row["normal_force_n"] > 1.0
            assert row["support_reaction_n"] < 0.05 * row["normal_force_n"]


def test_support_reaction_sums_the_constrained_nodes():
    from materialize.verify.continuum import _support_reaction

    reactions = {1: (1.0, 0.0, 0.0), 2: (-0.5, 2.0, 0.0), 3: (10.0, 10.0, 10.0)}
    magnitude, fx, fy, fz = _support_reaction(reactions, [1, 2])
    assert fx == pytest.approx(0.5)
    assert fy == pytest.approx(2.0)
    assert fz == pytest.approx(0.0)
    assert magnitude == pytest.approx(math.hypot(0.5, 2.0))


def test_symmetry_supports_pin_only_the_back_wall():
    from materialize.verify.continuum import _symmetry_supports

    points = {}
    index = 1
    for z in (-2.0, 0.0, 2.0):
        for angle in range(0, 360, 15):
            rad = math.radians(angle)
            points[index] = (12.0 * math.cos(rad), 12.0 * math.sin(rad), z)
            index += 1
    y_nodes, z_nodes, pin = _symmetry_supports(points, bore_radius=10.0)
    for node in y_nodes:
        assert points[node][0] < -5.0
        assert abs(points[node][1]) <= 0.05
    assert any(abs(points[node][2]) <= 0.05 for node in z_nodes)
    assert pin in y_nodes
    assert points[pin][0] == min(points[node][0] for node in y_nodes)


def test_gated_peak_skips_a_node_on_the_tab_stop():
    from materialize.verify.continuum import _gated_peak

    points = {1: (0.0, 0.0, 0.0), 2: (5.0, 0.0, 0.0), 3: (8.0, 0.0, 0.0)}
    nodal = {1: 10.0, 2: 80.0, 3: 40.0}
    # Node 2 is a tab-stop contact node. The gate must not pick it.
    assert _gated_peak(nodal, points, set(), {2}) == 3


def test_tube_active_pushes_a_node_that_is_already_inside():
    from materialize.verify.continuum import _tube_active

    points = {1: (9.95, 0.0, 0.0), 2: (10.2, 0.0, 0.0)}
    solved = {
        "displacement": {1: (0.0, 0.0, 0.0), 2: (-0.05, 0.0, 0.0)},
        "reactions": {},
    }
    active = _tube_active(points, [1, 2], 10.0, solved, {})
    # 0.05 mm inside the 10 mm tube is pushed out by that gap.
    assert active[1] == pytest.approx(0.05)
    # Still outside, and not moving inward past the surface.
    assert 2 not in active


def test_bore_fit_ignores_a_dense_relief_patch():
    """A back-wall patch at r=10.5 must not beat a bore that wraps the circle."""
    from materialize.verify.continuum import _bore_nodes

    points = {}
    index = 1
    for z in (0.0, 2.0):
        for angle in range(0, 360, 10):
            rad = math.radians(angle)
            # Leave the +X slot empty, the way the collar does.
            if abs(math.degrees(rad)) < 12 or abs(math.degrees(rad) - 360) < 12:
                continue
            points[index] = (10.3 * math.cos(rad), 10.3 * math.sin(rad), z)
            index += 1
    for z in (0.0, 0.4, 0.8, 1.2):
        for y in (-1.5, -0.5, 0.5, 1.5):
            points[index] = (-10.5, y, z)
            index += 1
    _nodes, radius = _bore_nodes(points, [], 14.0)
    assert radius == pytest.approx(10.3, abs=0.05)


@pytest.mark.slow
def test_beam_precheck_uses_declared_tab_numbers_only(printed_clamps):
    inertia = second_moment(10, 1.6)
    each = 1.2 / 2
    beam = force_for_deflection(each, 18, 3500, inertia)
    result = printed_clamps["fixed"]
    assert result["precheck"]["required_force_n"] == pytest.approx(beam, rel=0.001)
    assert result["fea"]["solver"] == "calculix-c3d10"
    assert result["closure_force_n"] < 20


def _ccx_frd(text: str) -> str:
    """Run a real CalculiX job and return the .frd text. Not a handwritten file."""
    _fea()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "job.inp"
        path.write_text(text, encoding="utf-8")
        proc = subprocess.run(
            ["ccx", "job"],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        frd = Path(tmp) / "job.frd"
        assert "Job finished" in proc.stdout, proc.stdout[-500:]
        assert frd.is_file()
        return frd.read_text(encoding="utf-8", errors="replace")


_TET = """*HEADING
tiny
*NODE
1, 0, 0, 0
2, 1, 0, 0
3, 0, 1, 0
4, 0, 0, 1
5, 0.5, 0, 0
6, 0.5, 0.5, 0
7, 0, 0.5, 0
8, 0, 0, 0.5
9, 0.5, 0, 0.5
10, 0, 0.5, 0.5
*ELEMENT, TYPE=C3D10, ELSET=ALL
1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
*MATERIAL, NAME=MAT
*ELASTIC
3500, 0.36
*SOLID SECTION, ELSET=ALL, MATERIAL=MAT
*STEP
*STATIC
*BOUNDARY
1, 1, 3, 0
2, 2, 3, 0
3, 3, 3, 0
*CLOAD
4, 3, -1
*NODE FILE
U, RF
*EL FILE
S
*END STEP
"""


@pytest.mark.slow
def test_frd_stress_is_keyed_by_node_not_element():
    """One C3D10 writes ten stress rows. Row 1 is node 1, not the element."""
    from materialize.verify.continuum import _nodal_von_mises, _parse_frd

    stress = _parse_frd(_ccx_frd(_TET), "STRESS")
    assert set(stress) >= set(range(1, 11))
    # Element id 1 is also node 1. Using it as the only stress key drops node 10.
    assert 10 in stress
    nodal = _nodal_von_mises(stress)
    assert nodal[1] != pytest.approx(nodal[10], rel=0.05)
    # Node 2 is in tension along Z in this load. Node 1 is in compression.
    assert stress[2][0][2] > 10.0
    assert stress[1][0][2] < -10.0


@pytest.mark.slow
def test_frd_reaction_is_projected_onto_the_radial_direction():
    """A global X reaction at a node on the Y axis is not a radial force."""
    from materialize.verify.continuum import _parse_frd, _radial_force

    text = _TET.replace("1, 0, 0, 0", "1, 0, 10, 0", 1)
    text = text.replace("2, 1, 0, 0", "2, 1, 10, 0", 1)
    text = text.replace("3, 0, 1, 0", "3, 0, 11, 0", 1)
    text = text.replace("4, 0, 0, 1", "4, 0, 10, 1", 1)
    text = text.replace("5, 0.5, 0, 0", "5, 0.5, 10, 0", 1)
    text = text.replace("6, 0.5, 0.5, 0", "6, 0.5, 10.5, 0", 1)
    text = text.replace("7, 0, 0.5, 0", "7, 0, 10.5, 0", 1)
    text = text.replace("8, 0, 0, 0.5", "8, 0, 10, 0.5", 1)
    text = text.replace("9, 0.5, 0, 0.5", "9, 0.5, 10, 0.5", 1)
    text = text.replace("10, 0, 0.5, 0.5", "10, 0, 10.5, 0.5", 1)
    text = text.replace("*CLOAD\n4, 3, -1", "*CLOAD\n4, 1, 5")
    forces = _parse_frd(_ccx_frd(text), "FORC")
    reaction = forces[1][0]
    radial = _radial_force(reaction, (0.0, 10.0, 0.0))
    # Component 0 is the global X force. The outward radial direction is +Y.
    assert abs(reaction[0]) > 0.5
    assert abs(radial - reaction[0]) > 0.5


@pytest.mark.slow
def test_thin_collar_without_relief_does_not_crash():
    """The 1.6 mm tabs with no relief used to abort ccx with a nonpositive jacobian."""
    _fea()
    from materialize.build import load_module
    from materialize.verify.continuum import solve_clamp

    geometry = load_module(COLLAR / "geometry.py")
    solid = geometry.collar(18, 10, 1.6, 1.2, relief=0)
    result = solve_clamp(solid, 3500, mesh_mm=1.4, tube_od_mm=0, screw_hole_mm=3.2)
    assert result["elements"] > 100
    assert 1.0 < result["closure_force_n"] < 80.0
    assert result["peak_on_support"] is False
