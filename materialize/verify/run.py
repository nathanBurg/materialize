"""Run the functional checks declared on a part module.

Flexures, snaps, and press fits use the beam formulas. A compliant clamp
meshes ``make_part()`` with CalculiX C3D10. The beam numbers on the spec are only
a pre-check. A feature whose thickness axis is Z flexes across layers and fails.
"""

from materialize.errors import CommandError
from materialize.verify.beams import (
    bending_stress,
    fea_cantilever,
    force_for_deflection,
    second_moment,
    tip_deflection,
)
from materialize.verify.continuum import SOLVER, _SUPPORT_REACTION_FRACTION, screw_preload_n, solve_clamp
from materialize.verify.materials import material
from materialize.verify.spec import FunctionSpec


def verify_module(module, params: dict | None = None) -> dict:
    specs = _specs(module, params or {})
    solid = _solid(module, params or {})
    features = [evaluate(spec, solid) for spec in specs]
    solver = SOLVER if any(item.get("fea", {}).get("solver") == SOLVER for item in features) else "local-euler-bernoulli"
    return {
        "ok": all(item["ok"] for item in features) if features else True,
        "solver": solver,
        "features": features,
    }


def evaluate(spec: FunctionSpec, solid=None) -> dict:
    if not isinstance(spec, FunctionSpec):
        raise CommandError("FUNCTIONS entries must be FunctionSpec values")
    stock = material(spec.material)
    modulus = float(stock["modulus_mpa"])
    allowable = float(stock["yield_mpa"]) / float(spec.safety_factor)
    reasons = []
    if spec.thickness_axis == "z":
        reasons.append(
            f"{spec.name} flexes across layers (thickness axis Z). "
            "Print the bending thickness in the XY plane."
        )
    if spec.kind == "compliant_clamp":
        detail = _clamp(spec, modulus, allowable, reasons, solid)
    elif spec.kind == "flexure":
        detail = _flexure(spec, modulus, allowable, reasons)
    elif spec.kind == "snap_fit":
        detail = _snap(spec, modulus, allowable, reasons)
    else:
        detail = _press(spec, modulus, allowable, reasons)
    detail["fatigue_margin"] = _fatigue(detail.get("stress_mpa"), allowable)
    return {
        "name": spec.name,
        "kind": spec.kind,
        "load_path": spec.load_path,
        "orientation": spec.orientation,
        "material": spec.material,
        "thickness_axis": spec.thickness_axis,
        "anisotropy": "across layers" if spec.thickness_axis == "z" else "in plane",
        "ok": not reasons,
        "reasons": reasons,
        **detail,
    }


def _beam_precheck(spec: FunctionSpec, modulus: float):
    """Fast beam estimate from the declared tab numbers. Not the verdict."""
    if min(spec.length_mm, spec.width_mm, spec.thickness_mm, spec.gap_mm) <= 0:
        return None
    if spec.count < 1:
        return None
    inertia = second_moment(spec.width_mm, spec.thickness_mm)
    each = spec.gap_mm / spec.count
    required = force_for_deflection(each, spec.length_mm, modulus, inertia)
    analytic = tip_deflection(required, spec.length_mm, modulus, inertia)
    fea = fea_cantilever(spec.length_mm, modulus, inertia, required)
    return {
        "solver": "local-euler-bernoulli",
        "required_force_n": round(required, 3),
        "analytic_tip_mm": round(analytic, 4),
        "beam_fea_tip_mm": round(fea["tip_mm"], 4),
        "note": "Declared tab dimensions only. The continuum result is the verdict.",
    }


def _solid(module, params: dict):
    if not hasattr(module, "make_part"):
        return None
    try:
        return module.make_part(**params)
    except TypeError:
        return module.make_part()


def _beam(spec: FunctionSpec, modulus: float):
    for name in ("length_mm", "width_mm", "thickness_mm"):
        if float(getattr(spec, name)) <= 0:
            raise CommandError(f"{spec.name} {name} must be positive")
    inertia = second_moment(spec.width_mm, spec.thickness_mm)
    return inertia


def _clamp(spec: FunctionSpec, modulus: float, allowable: float, reasons: list[str], solid) -> dict:
    if solid is None:
        if spec.thickness_axis == "z":
            return {
                "stress_mpa": None,
                "allowable_mpa": round(allowable, 3),
                "preload_n": None,
                "fea": {"solver": SOLVER},
            }
        raise CommandError(f"{spec.name} needs make_part() so the clamp mesh comes from the CAD")
    preload = screw_preload_n(spec.screw_diameter_mm, spec.torque_nm, spec.torque_coefficient)
    measured_bore = spec.measured_bore_diameter_mm
    measured_gap = spec.measured_slot_gap_mm
    verified = (
        measured_bore is not None
        and measured_bore > 0
        and measured_gap is not None
        and measured_gap > 0
    )
    bore_tol = 0.0 if spec.bore_tolerance_mm is None else max(0.0, spec.bore_tolerance_mm)
    tube_tol = max(0.0, spec.tube_tolerance_mm)
    extra = bore_tol / 2.0 + tube_tol / 2.0
    friction_note = (
        f"Friction {spec.friction:g} is an assumption for dry PLA on a smooth tube, "
        "not a measurement of this part."
    )
    if verified:
        assumption = (
            "grip is an elastic estimate at the measured bore and slot gap. "
            "Screw-head friction and creep are not measured. " + friction_note
        )
    else:
        assumption = (
            "as-printed bore and slot gap were not measured, so grip is unverified. "
            + friction_note
        )
    common = dict(
        preload_n=preload,
        tube_od_mm=spec.tube_od_mm,
        friction=spec.friction,
        screw_hole_mm=spec.screw_hole_mm,
    )
    if verified:
        common["target_bore_mm"] = measured_bore
        common["target_gap_mm"] = measured_gap
    nominal = solve_clamp(solid, modulus, **common)
    loose = (
        nominal
        if extra <= 1e-9
        else solve_clamp(solid, modulus, radial_clearance_extra_mm=extra, **common)
    )
    tight = (
        nominal
        if extra <= 1e-9
        else solve_clamp(solid, modulus, radial_clearance_extra_mm=-extra, **common)
    )
    if spec.tube_od_mm > 0 and spec.required_grip_n <= 0 and spec.required_torque_nmm <= 0:
        reasons.append(f"{spec.name} needs a required grip force or holding torque")
    else:
        cases = [("nominal", nominal)]
        if loose is not nominal:
            cases.append(("loose clearance", loose))
        if tight is not nominal:
            cases.append(("tight interference", tight))
        for label, case in cases:
            hot = max(case["fillet_stress_mpa"], case.get("gated_peak_mpa") or 0.0)
            if case["fillet_stress_mpa"] > allowable:
                reasons.append(
                    f"{spec.name} {label} fillet von Mises {case['fillet_stress_mpa']:.1f} MPa exceeds "
                    f"allowable {allowable:.1f} MPa under the {preload:.0f} N screw preload"
                )
            elif hot > allowable:
                where = case.get("gated_peak_location_mm") or case.get("peak_location_mm") or []
                where = [round(float(value), 2) for value in where]
                reasons.append(
                    f"{spec.name} {label} process-zone von Mises {hot:.1f} MPa at {where} exceeds "
                    f"allowable {allowable:.1f} MPa. This is the mean in the band 1 to 2.5 mm "
                    "off the sharp corner, not the nodal peak on the edge."
                )
            normal = case.get("normal_force_n") or 0.0
            reaction = case.get("support_reaction_n") or 0.0
            if normal > 1.0 and reaction > _SUPPORT_REACTION_FRACTION * normal:
                reasons.append(
                    f"{spec.name} {label} support reaction {reaction:.1f} N is "
                    f"{100.0 * reaction / normal:.1f}% of the {normal:.0f} N contact force. "
                    "The screw load is internal, so the support should carry about zero."
                )
            if case.get("gap_closes_before_grip"):
                reasons.append(
                    f"{spec.name} {label} tabs meet before the bore grips the tube "
                    f"(diameter band +/- {extra * 2:.2f} mm)"
                )
            elif verified and spec.required_grip_n > 0 and case.get("grip_n", 0.0) + 1e-9 < spec.required_grip_n:
                reasons.append(
                    f"{spec.name} {label} grip {case['grip_n']:.1f} N is below the required "
                    f"{spec.required_grip_n:.1f} N (friction {spec.friction:g} times the normal force)"
                )
            elif (
                verified
                and spec.required_torque_nmm > 0
                and case.get("friction_torque_nmm", 0.0) + 1e-9 < spec.required_torque_nmm
            ):
                reasons.append(
                    f"{spec.name} {label} holding torque {case['friction_torque_nmm']:.1f} N*mm is below "
                    f"the required {spec.required_torque_nmm:.1f} N*mm (friction {spec.friction:g})"
                )
        if spec.tube_od_mm > 0 and spec.required_grip_n > 0 and not verified:
            reasons.append(
                f"{spec.name} grip is unverified. The as-printed bore, the slot gap, "
                "screw-head friction, and creep were not measured. "
                f"The elastic holding force at the CAD fit is {nominal.get('grip_n', 0.0):.1f} N "
                f"against {spec.required_grip_n:.1f} N, which is not a pass."
            )
    stresses = [
        case["fillet_stress_mpa"]
        for case in (nominal, loose, tight)
    ] + [
        case.get("gated_peak_mpa") or 0.0
        for case in (nominal, loose, tight)
    ]
    detail = {
        "closure_force_n": nominal["closure_force_n"],
        "gap_mm": nominal["gap_mm"],
        "preload_n": round(preload, 3),
        "stress_mpa": max(stresses),
        "tab_touch_force_n": nominal.get("tab_touch_force_n"),
        "grip_n": nominal.get("grip_n"),
        "grip_status": "verified" if verified else "unverified",
        "holding_torque_nmm": nominal.get("friction_torque_nmm"),
        "required_grip_n": spec.required_grip_n,
        "required_torque_nmm": spec.required_torque_nmm,
        "allowable_mpa": round(allowable, 3),
        "tolerance": {
            "bore_oversize_mm": round(bore_tol, 4),
            "tube_undersize_mm": round(tube_tol, 4),
            "radial_extra_mm": round(extra, 4),
            "radial_interference_mm": round(extra, 4),
            "measured_bore_diameter_mm": measured_bore,
            "measured_slot_gap_mm": measured_gap,
            "assumption": assumption,
        },
        "nominal": _contact_public(nominal),
        "worst_case": _contact_public(loose),
        "tight_case": _contact_public(tight),
        "fea": nominal,
        "precheck": _beam_precheck(spec, modulus),
    }
    return detail


def _contact_public(fea: dict) -> dict:
    return {
        "tab_touch_force_n": fea.get("tab_touch_force_n"),
        "grip_n": fea.get("grip_n"),
        "friction_torque_nmm": fea.get("friction_torque_nmm"),
        "fillet_stress_mpa": fea.get("fillet_stress_mpa"),
        "peak_stress_mpa": fea.get("peak_stress_mpa"),
        "gated_peak_mpa": fea.get("gated_peak_mpa"),
        "peak_location_mm": fea.get("peak_location_mm"),
        "gated_peak_location_mm": fea.get("gated_peak_location_mm"),
        "support_reaction_n": fea.get("support_reaction_n"),
        "normal_force_n": fea.get("normal_force_n"),
        "clearance_mm": fea.get("clearance_mm"),
        "gap_closes_before_grip": fea.get("gap_closes_before_grip"),
    }


def _flexure(spec: FunctionSpec, modulus: float, allowable: float, reasons: list[str]) -> dict:
    inertia = _beam(spec, modulus)
    if spec.load_n <= 0 or spec.min_deflection_mm <= 0:
        raise CommandError(f"{spec.name} needs load_n and min_deflection_mm")
    tip = tip_deflection(spec.load_n, spec.length_mm, modulus, inertia)
    stress = bending_stress(spec.load_n, spec.length_mm, spec.thickness_mm, inertia)
    fea = fea_cantilever(spec.length_mm, modulus, inertia, spec.load_n)
    _agree(spec, tip, fea["tip_mm"], reasons)
    if tip < spec.min_deflection_mm:
        reasons.append(
            f"{spec.name} deflects {tip:.3f} mm under {spec.load_n:.1f} N; "
            f"the feature needs {spec.min_deflection_mm:.3f} mm"
        )
    if stress > allowable:
        reasons.append(f"{spec.name} stress {stress:.1f} MPa exceeds allowable {allowable:.1f} MPa")
    return {
        "deflection_mm": round(tip, 4),
        "stress_mpa": round(stress, 3),
        "allowable_mpa": round(allowable, 3),
        "fea": _fea_public(fea, spec.thickness_mm, inertia),
    }


def _snap(spec: FunctionSpec, modulus: float, allowable: float, reasons: list[str]) -> dict:
    inertia = _beam(spec, modulus)
    if spec.insertion_mm <= 0 or spec.retention_force_n <= 0:
        raise CommandError(f"{spec.name} needs insertion_mm and retention_force_n")
    strain = 3.0 * spec.insertion_mm * spec.thickness_mm / (2.0 * spec.length_mm**2)
    limit = allowable / modulus
    retention_deflection = spec.retention_mm if spec.retention_mm > 0 else spec.insertion_mm
    retention = force_for_deflection(retention_deflection, spec.length_mm, modulus, inertia)
    stress = strain * modulus
    if strain > limit:
        reasons.append(
            f"{spec.name} insertion strain {strain:.4f} exceeds the allowable strain {limit:.4f}"
        )
    if retention < spec.retention_force_n:
        reasons.append(
            f"{spec.name} retains {retention:.2f} N; the feature needs {spec.retention_force_n:.2f} N"
        )
    return {
        "insertion_strain": round(strain, 5),
        "allowable_strain": round(limit, 5),
        "retention_force_n": round(retention, 3),
        "stress_mpa": round(stress, 3),
        "allowable_mpa": round(allowable, 3),
    }


def _press(spec: FunctionSpec, modulus: float, allowable: float, reasons: list[str]) -> dict:
    if spec.diameter_mm <= 0 or spec.interference_mm <= 0:
        raise CommandError(f"{spec.name} needs diameter_mm and interference_mm")
    hoop = modulus * spec.interference_mm / spec.diameter_mm
    if hoop > allowable:
        reasons.append(
            f"{spec.name} hoop stress {hoop:.1f} MPa exceeds allowable {allowable:.1f} MPa"
        )
    return {
        "hoop_stress_mpa": round(hoop, 3),
        "stress_mpa": round(hoop, 3),
        "allowable_mpa": round(allowable, 3),
    }


def _agree(spec: FunctionSpec, analytic: float, fea_tip: float, reasons: list[str]) -> None:
    scale = max(abs(analytic), 1e-6)
    if abs(analytic - fea_tip) / scale > 0.02:
        reasons.append(
            f"{spec.name} analytic deflection {analytic:.4f} mm and beam FEA {fea_tip:.4f} mm disagree"
        )


def _fea_public(fea: dict, thickness: float, inertia: float) -> dict:
    stress = abs(fea["root_moment_nmm"]) * (thickness / 2.0) / inertia
    return {
        "solver": fea["solver"],
        "elements": fea["elements"],
        "tip_mm": round(fea["tip_mm"], 4),
        "stress_mpa": round(stress, 3),
    }


def _fatigue(stress, allowable: float):
    if not stress or stress <= 0:
        return None
    return round(allowable / stress, 3)


def _specs(module, params: dict) -> list[FunctionSpec]:
    if hasattr(module, "functions"):
        try:
            declared = module.functions(**params)
        except TypeError as exc:
            raise CommandError(f"functions rejected params: {exc}") from exc
    else:
        declared = getattr(module, "FUNCTIONS", None) or []
    specs = []
    for item in declared:
        if not isinstance(item, FunctionSpec):
            raise CommandError("FUNCTIONS entries must be FunctionSpec values")
        specs.append(item)
    return list(specs)
