"""Run the playbook checks that can be decided from a part or assembly module."""

from pathlib import Path

from materialize.build import load_module
from materialize.components.heat_set import InsertSpec, audit_boss, undeclared_cavities
from materialize.errors import CommandError
from materialize.qa.assembly import (
    check_manual,
    check_plate_grouping,
    check_plates,
    clearance,
    label_of,
    parse_plates,
)
from materialize.qa.gcode import check_holes
from materialize.qa.ids import check_declaration
from materialize.qa.mesh import overhang_findings, watertight_errors, weld_mesh


def check_path(module_path: Path, params: dict | None = None) -> dict:
    module = load_module(Path(module_path))
    findings = []
    findings.extend(_cad_backend(module))
    findings.extend(_practice(module))
    findings.extend(_inserts(module, params or {}))
    findings.extend(_clearance(module, params or {}))
    findings.extend(_manual(module, module_path, params or {}))
    opt_outs = []
    reason = print_opt_out(module)
    overhang_reason = overhang_opt_out(module)
    if reason:
        opt_outs.append({"check": "print", "reason": reason})
    if overhang_reason:
        opt_outs.append({"check": "overhang", "reason": overhang_reason})
    if not reason and (hasattr(module, "make_part") or hasattr(module, "print_mesh")):
        findings.extend(_mesh(module, params or {}, skip_overhang=bool(overhang_reason)))
    findings.extend(_holes(module))
    findings.extend(_functions(module, params or {}))
    findings.extend(check_declaration(module, getattr(module, "PART_NAME", Path(module_path).stem)))
    errors = [item for item in findings if item.get("severity") == "error"]
    return {
        "ok": not errors,
        "module": str(module_path),
        "findings": findings,
        "opt_outs": opt_outs,
    }


def print_opt_out(module) -> str:
    """Recorded reason for skipping every print-mesh check. Empty means they run."""
    raw = getattr(module, "CHECK_OPT_OUT", None)
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("print") or "").strip()


def overhang_opt_out(module) -> str:
    """Recorded reason for skipping only the overhang check. Empty means it runs."""
    raw = getattr(module, "CHECK_OPT_OUT", None)
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("overhang") or "").strip()


def _cad_backend(module) -> list[dict]:
    backend = str(getattr(module, "CAD_BACKEND", "build123d") or "build123d").strip().lower()
    if backend in {"onshape", "fusion", "solidworks"}:
        return [
            {
                "check": "cad",
                "severity": "error",
                "message": f"CAD backend {backend} is not used. Parts are build123d (or OpenSCAD meshes).",
            }
        ]
    return []


def _practice(module) -> list[dict]:
    findings = []
    if getattr(module, "PRESS_IN_PRINT", False):
        findings.append(
            {
                "check": "bearing",
                "severity": "error",
                "message": "bearings press in after printing",
            }
        )
    if hasattr(module, "PART_NAMES"):
        names = [str(name).strip() for name in (getattr(module, "PART_NAMES") or [])]
        if not any(names):
            findings.append(
                {
                    "check": "manual",
                    "severity": "error",
                    "message": "PART_NAMES is empty",
                }
            )
    joints = [str(name) for name in getattr(module, "GLUED_SERVICE_JOINTS", []) or []]
    if joints:
        joined = ", ".join(joints)
        findings.append(
            {
                "check": "glue",
                "severity": "error",
                "message": f"glue is reserved for joints that will not need service ({joined})",
            }
        )
    return findings


def store_check(module_path: Path, params: dict | None, job_dir: Path | None = None) -> dict:
    """Run check and bind the result to the module and model hash."""
    result = check_path(module_path, params)
    return {
        "ok": bool(result["ok"]),
        "module_sha256": bound_hash(module_path, job_dir),
        "findings": result["findings"],
        "opt_outs": result["opt_outs"],
    }


def bound_hash(module_path: Path, job_dir: Path | None = None) -> str:
    from materialize.meta import sha256_bytes

    data = Path(module_path).read_bytes()
    if job_dir is not None:
        model = Path(job_dir) / "model.3mf"
        if model.is_file():
            data += b"\0" + model.read_bytes()
    return sha256_bytes(data)


def _inserts(module, params: dict) -> list[dict]:
    expects = _declares_bosses(module, params)
    findings = []
    specs = []
    if not hasattr(module, "insert_bosses"):
        if expects:
            findings.append(
                {
                    "check": "heat_set",
                    "severity": "error",
                    "message": "print spec declares insert bosses but insert_bosses() is missing",
                }
            )
    else:
        try:
            bosses = module.insert_bosses(**params)
        except TypeError as exc:
            raise CommandError(f"insert_bosses rejected params: {exc}") from exc
        for item in bosses:
            spec = item.get("spec") if isinstance(item, dict) else None
            if not isinstance(spec, InsertSpec):
                findings.append(
                    {
                        "check": "heat_set",
                        "severity": "error",
                        "message": "insert bosses must be built with heat_set_boss and an InsertSpec",
                    }
                )
                continue
            origin = item.get("origin") or (0.0, 0.0, 0.0)
            axis = item.get("axis") or (0.0, 0.0, 1.0)
            specs.append((spec, origin, axis))
        if bosses and not specs:
            return findings
        if specs and not hasattr(module, "make_part"):
            findings.append(
                {
                    "check": "heat_set",
                    "severity": "error",
                    "message": "heat-set audit needs make_part(); the declared boss solid is not the part",
                }
            )
            return findings
    if not hasattr(module, "make_part"):
        return findings
    try:
        part = module.make_part(**params)
    except TypeError as exc:
        raise CommandError(f"make_part rejected params: {exc}") from exc
    for spec, origin, axis in specs:
        for message in audit_boss(part, spec, origin=tuple(origin), axis=tuple(axis)):
            findings.append({"check": "heat_set", "severity": "error", "message": message})
    origins = [tuple(origin) for _spec, origin, _axis in specs]
    plain_holes = [
        item
        for item in (getattr(module, "HOLES", []) or [])
        if isinstance(item, dict) and str(item.get("kind") or "").lower() == "hole"
    ]
    for message in undeclared_cavities(part, origins, plain_holes):
        findings.append({"check": "heat_set", "severity": "error", "message": message})
    return findings


def _declares_bosses(module, params: dict) -> bool:
    if not hasattr(module, "print_spec"):
        return False
    try:
        spec = module.print_spec(**params)
    except TypeError:
        return False
    return bool(getattr(spec, "bosses", None))


def _clearance(module, params: dict) -> list[dict]:
    if not hasattr(module, "make_assembly"):
        return []
    purchased = [str(name) for name in getattr(module, "PURCHASED_PARTS", []) or []]
    keepouts = []
    if hasattr(module, "keep_outs"):
        try:
            keepouts = list(module.keep_outs(**params))
        except TypeError as exc:
            raise CommandError(f"keep_outs rejected params: {exc}") from exc
    try:
        assembly = module.make_assembly(**params)
    except TypeError as exc:
        raise CommandError(f"make_assembly rejected params: {exc}") from exc
    parts = list(getattr(assembly, "children", []) or [])
    return clearance(parts, keepouts, purchased)


def _manual(module, module_path: Path, params: dict) -> list[dict]:
    manual = getattr(module, "MANUAL", None)
    path = None
    if isinstance(manual, (str, Path)) and Path(manual).is_file():
        path = Path(manual)
    elif manual is None and hasattr(module, "make_assembly"):
        candidate = Path(module_path).resolve().parent / "manual" / "manual.md"
        if candidate.is_file():
            path = candidate
    if path is not None:
        text = path.read_text(encoding="utf-8")
    elif isinstance(manual, str):
        text = manual
    else:
        return []
    names = _component_names(module, params)
    if not any(str(name).strip() for name in names):
        return [
            {
                "check": "manual",
                "severity": "error",
                "message": "PART_NAMES is empty",
            }
        ]
    rows = parse_plates(text)
    findings = check_plates(rows)
    findings.extend(check_plate_grouping(rows, names))
    findings.extend(check_manual(text, names))
    return findings


def _component_names(module, params: dict) -> list[str]:
    """Assembly children when the module builds one. PART_NAMES is only a fallback."""
    if hasattr(module, "make_assembly"):
        try:
            assembly = module.make_assembly(**params)
        except TypeError as exc:
            raise CommandError(f"make_assembly rejected params: {exc}") from exc
        names = []
        for child in list(getattr(assembly, "children", []) or []):
            label = label_of(child).strip()
            if label and label != "part":
                names.append(label)
        if names:
            return names
    return [str(name) for name in getattr(module, "PART_NAMES", []) or []]


def _mesh(module, params: dict, skip_overhang: bool = False) -> list[dict]:
    if hasattr(module, "print_mesh"):
        try:
            part = module.print_mesh(**params)
        except TypeError:
            part = module.print_mesh()
    elif hasattr(module, "make_part"):
        try:
            part = module.make_part(**params)
        except TypeError as exc:
            raise CommandError(f"make_part rejected params: {exc}") from exc
    else:
        return []
    vertices, triangles = part.tessellate(0.2)
    welded, faces = weld_mesh(vertices, triangles)
    findings = []
    for message in watertight_errors(welded, faces):
        findings.append({"check": "watertight", "severity": "error", "message": message})
    if not skip_overhang:
        findings.extend(overhang_findings(welded, faces))
    return findings


def _functions(module, params: dict) -> list[dict]:
    from materialize.verify.run import verify_module

    report = verify_module(module, params)
    findings = []
    for feature in report["features"]:
        for reason in feature["reasons"]:
            findings.append({"check": "function", "severity": "error", "message": reason})
    return findings


def _holes(module) -> list[dict]:
    gcode = getattr(module, "GCODE", None)
    holes = getattr(module, "HOLES", None)
    if not gcode or not holes:
        return []
    text = Path(gcode).read_text(encoding="utf-8") if Path(str(gcode)).is_file() else str(gcode)
    solids = list(getattr(module, "SOLIDS", []) or [])
    return check_holes(text, list(holes), solids)
