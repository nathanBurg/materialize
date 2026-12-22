"""OrcaSlicer as an external process, plus slice_info warnings."""

import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from materialize import jobs
from materialize.errors import CommandError
from materialize.idregistry import slice_settings_hash
from materialize.meta import PINNED_ORCA, bed_type, printer_key, resolve_profile_names, sha256_file
from materialize.modifiers import write_project_3mf
from materialize.print_spec import load_print_json


def orca_executable() -> str:
    return os.environ.get("ORCA_SLICER", "orca-slicer")


def orca_argv(
    model_3mf: Path,
    output_dir: Path,
    export_name: str = "job.gcode.3mf",
    profiles: Path | None = None,
    bed: str | None = None,
    names: dict | None = None,
    process_file: Path | None = None,
) -> list[str]:
    paths = profile_paths_or_error(profiles, names)
    if process_file is not None:
        paths = dict(paths)
        paths["process"] = Path(process_file)
    machine, process, filament = paths["machine"], paths["process"], paths["filament"]
    return [
        orca_executable(),
        "--slice",
        "0",
        "--arrange",
        "1",
        "--load-settings",
        f"{machine};{process}",
        "--load-filaments",
        str(filament),
        "--curr-bed-type",
        bed or bed_type(),
        "--export-3mf",
        export_name,
        "--outputdir",
        str(output_dir),
        str(model_3mf),
    ]


def parse_slice_info(text: str) -> dict:
    """Pull time and grams out of slice_info.config.

    An empty printer model id is a warning on every machine. The gcode header
    `printer_model` is filled in and is the value to trust. An empty filament
    weight is also a warning.
    """
    result = {
        "estimated_seconds": None,
        "estimated_grams": None,
        "printer_model_id": "",
        "warnings": [],
    }
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        result["warnings"].append(f"slice_info.config did not parse: {exc}")
        return result
    grams = None
    filament_grams = None
    saw_model = False
    saw_weight = False
    for node in root.iter():
        if _local(node.tag) != "metadata":
            continue
        key = (node.attrib.get("key") or "").strip().lower()
        value = (node.attrib.get("value") or "").strip()
        if key in {"prediction", "print_time"}:
            result["estimated_seconds"] = _number(value)
        elif key == "weight":
            saw_weight = True
            grams = _number(value)
        elif key in {"used_g", "filament_used_g", "used_m"}:
            if key != "used_m":
                saw_weight = True
                filament_grams = _number(value)
        elif key == "printer_model_id":
            saw_model = True
            result["printer_model_id"] = value
    result["estimated_grams"] = filament_grams if filament_grams is not None else grams
    if not saw_model or not result["printer_model_id"]:
        result["warnings"].append(
            "slice_info printer model id is empty; printer_model from the gcode header is used when it is present"
        )
    if not saw_weight or result["estimated_grams"] is None:
        result["warnings"].append(
            "slice_info filament weight is empty; confirm grams on a real slice"
        )
    return result


def slice_job(job_dir: Path) -> dict:
    job_dir = Path(job_dir)
    if jobs.is_assembly(job_dir):
        raise CommandError(
            "assemblies cannot be sliced; they have no model.3mf. Slice a part job instead"
        )
    job = jobs.load(job_dir)
    if job["status"] in {"slice_approved", "queued"}:
        jobs.transition(job_dir, "design_approved")
        job = jobs.load(job_dir)
    if job["status"] != "design_approved":
        raise CommandError("approve the design before slicing")
    model = (job_dir / "model.3mf").resolve()
    if not model.is_file():
        raise CommandError("model.3mf is missing; build the part first")
    from materialize.preflight import check_orca_libraries, preflight_skipped

    if not preflight_skipped():
        check_orca_libraries()
    # The previous slice and its ID stop describing this job before a new gcode is written.
    job["slice"] = None
    job.pop("part_id", None)
    jobs.save(job_dir, job)
    output = (job_dir / "slice_out").resolve()
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    export_name = "job.gcode.3mf"
    spec = load_print_json(job_dir / "print.json")
    try:
        names = resolve_profile_names(spec)
    except FileNotFoundError as exc:
        raise CommandError(str(exc)) from exc
    paths = profile_paths_or_error(None, names)
    process_file = None
    if spec is not None and spec.overrides:
        process_file = output / "process.json"
        _write_process_override(paths["process"], process_file, spec.overrides)
    slice_model = model
    if spec is not None and spec.bosses:
        slice_model = output / "slice-input.3mf"
        write_project_3mf(model, slice_model, spec.bosses, part_name=job["name"])
    argv = orca_argv(slice_model, output, export_name, names=names, process_file=process_file)
    try:
        # cwd is the output dir so Orca's headless 00000.log stays with the slice.
        proc = subprocess.run(argv, capture_output=True, text=True, check=False, cwd=output)
    except FileNotFoundError as exc:
        raise CommandError(
            "orca-slicer was not found. Set ORCA_SLICER to the binary. "
            "A stand-in can write job.gcode.3mf and slice_info.config into --outputdir."
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CommandError(f"orca-slicer exited {proc.returncode}: {detail[-2000:]}")
    produced = _find_gcode(output, export_name)
    if produced is None:
        raise CommandError("slicer did not write a .gcode.3mf")
    target = job_dir / "job.gcode.3mf"
    shutil.copyfile(produced, target)
    from materialize.meta import sha256_file

    gcode_sha = sha256_file(target)
    info_text = _read_slice_info(output, target)
    parsed = parse_slice_info(info_text) if info_text is not None else {
        "estimated_seconds": None,
        "estimated_grams": None,
        "printer_model_id": "",
        "warnings": ["slice_info.config was not produced"],
    }
    header_model = gcode_printer_model(target)
    if not parsed["printer_model_id"] and header_model:
        parsed["warnings"] = [
            note if "gcode header" not in note else f"{note} ({header_model})"
            for note in parsed["warnings"]
        ]
    record_paths = dict(paths)
    if process_file is not None:
        record_paths["process"] = process_file
    try:
        records = _records(record_paths)
        printer = printer_key(names)
    except FileNotFoundError as exc:
        raise CommandError(str(exc)) from exc
    slice_record = {
        "printer": printer,
        "profile_names": names,
        "bed_type": bed_type(),
        "estimated_seconds": parsed["estimated_seconds"],
        "estimated_grams": parsed["estimated_grams"],
        "printer_model_id": parsed["printer_model_id"],
        "printer_model": header_model or parsed["printer_model_id"],
        "warnings": parsed["warnings"],
        "profiles": records,
        "process_overrides": dict(spec.overrides) if spec is not None else {},
        "bosses": [boss.to_json() for boss in spec.bosses] if spec is not None else [],
        "orca": os.environ.get("ORCA_SLICER_VERSION", PINNED_ORCA),
        "model_sha256": sha256_file(model),
    }
    qa_findings = _print_qa(job_dir, job, target, printer, slice_settings_hash(slice_record))
    job = jobs.load(job_dir)
    job["slice_qa"] = {
        "gcode_sha256": gcode_sha,
        "ok": not qa_findings,
        "findings": qa_findings,
    }
    jobs.save(job_dir, job)
    if qa_findings:
        raise CommandError("print QA failed: " + "; ".join(qa_findings))
    job.pop("gcode_sha256", None)
    job["slice"] = slice_record
    job["status"] = "design_approved"
    jobs.save(job_dir, job)
    return {
        "job": str(job_dir),
        "status": "design_approved",
        "gcode": str(target),
        "estimated_seconds": parsed["estimated_seconds"],
        "estimated_grams": parsed["estimated_grams"],
        "printer": printer,
        "printer_model": header_model or parsed["printer_model_id"],
        "warnings": parsed["warnings"],
    }


def profile_paths_or_error(profiles: Path | None, names: dict | None = None) -> dict[str, Path]:
    from materialize.meta import profile_paths

    try:
        paths = profile_paths(profiles, names)
    except FileNotFoundError as exc:
        raise CommandError(str(exc)) from exc
    for path in paths.values():
        if not path.is_file():
            raise CommandError(f"missing pinned profile {path}")
    return paths


def _write_process_override(source: Path, dest: Path, overrides: dict[str, str]) -> None:
    data = json.loads(Path(source).read_text(encoding="utf-8"))
    for key, value in overrides.items():
        current = data.get(key)
        data[key] = [value] if isinstance(current, list) else value
    dest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _records(paths: dict[str, Path]) -> dict[str, dict[str, str]]:
    records = {}
    for kind, path in paths.items():
        name = path.stem
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, dict) and loaded.get("name"):
            name = str(loaded["name"])
        records[kind] = {"name": name, "sha256": sha256_file(path)}
    return records


def gcode_printer_model(path: Path) -> str:
    """Read `; printer_model = ...` from the sliced gcode. slice_info leaves this blank."""
    if not zipfile.is_zipfile(path):
        return ""
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.endswith(".gcode"):
                continue
            with archive.open(name) as handle:
                blob = _read_gcode_header(handle)
            text = blob.decode("utf-8", "replace")
            for line in text.splitlines():
                raw = line.strip()
                if raw.startswith(";"):
                    raw = raw[1:].strip()
                key, sep, value = raw.partition("=")
                if sep != "=":
                    key, sep, value = raw.partition(":")
                if key.strip().lower() == "printer_model" and value.strip():
                    return value.strip()
    return ""


def _read_gcode_header(handle) -> bytes:
    """Orca writes `printer_model` in CONFIG_BLOCK, tens of KB into the file."""
    chunks = []
    total = 0
    cap = 256 * 1024
    marker = b"CONFIG_BLOCK_END"
    while total < cap:
        piece = handle.read(min(8192, cap - total))
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
        if marker in piece or marker in b"".join(chunks[-2:]):
            break
    data = b"".join(chunks)
    end = data.find(marker)
    if end != -1:
        data = data[: end + len(marker)]
    return data


def _find_gcode(output: Path, export_name: str) -> Path | None:
    preferred = output / export_name
    if preferred.is_file():
        return preferred
    found = sorted(output.rglob("*.gcode.3mf"))
    return found[0] if found else None


def _print_qa(job_dir: Path, job: dict, gcode_path: Path, printer: str, settings_hash: str) -> list[str]:
    """Overhang scan, target-printer match, and hole perimeters when the part declares them."""
    module = _load_job_module(job)
    findings = []
    if module is not None:
        target = getattr(module, "TARGET_PRINTER", None)
        if target and str(target).strip().lower() != printer:
            findings.append(f"sliced with the {printer} profile; this part targets {target}")
        findings.extend(_overhang_messages(module, job.get("params") or {}))
        holes = list(getattr(module, "HOLES", []) or [])
        solids = list(getattr(module, "SOLIDS", []) or [])
    else:
        holes = []
        solids = []
    if module is not None:
        from materialize.qa.ids import check_slice

        findings.extend(check_slice(module, job["name"], settings_hash))
    sidecar = job_dir / "features.json"
    if sidecar.is_file():
        import json

        declared = json.loads(sidecar.read_text(encoding="utf-8"))
        holes = list(declared.get("holes") or holes)
        solids = list(declared.get("solids") or solids)
    if holes or solids:
        from materialize.qa.gcode import arranged_placement, check_holes

        text = _gcode_text(gcode_path)
        findings.extend(
            item["message"]
            for item in check_holes(text, holes, solids, placement=arranged_placement(gcode_path))
        )
    return findings


def _load_job_module(job: dict):
    module_path = job.get("module")
    if not module_path or not Path(module_path).is_file():
        return None
    from materialize.build import load_module

    return load_module(Path(module_path))


def _overhang_messages(module, params: dict) -> list[str]:
    from materialize.qa.run import overhang_opt_out, print_opt_out

    if print_opt_out(module) or overhang_opt_out(module):
        return []
    if not hasattr(module, "print_mesh") and not hasattr(module, "make_part"):
        return []
    from materialize.qa.mesh import overhang_findings

    if hasattr(module, "print_mesh"):
        part = module.print_mesh(**params) if _accepts_params(module.print_mesh) else module.print_mesh()
    else:
        part = module.make_part(**params)
    vertices, triangles = part.tessellate(0.2)
    return [item["message"] for item in overhang_findings(vertices, triangles)]


def _accepts_params(func) -> bool:
    import inspect

    try:
        inspect.signature(func).bind()
        return False
    except TypeError:
        return True


def _gcode_text(path: Path) -> str:
    if zipfile.is_zipfile(path):
        chunks = []
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.endswith(".gcode"):
                    chunks.append(archive.read(name).decode("utf-8", "replace"))
        return "\n".join(chunks)
    return path.read_text(encoding="utf-8", errors="replace")


def _read_slice_info(output: Path, gcode: Path) -> str | None:
    direct = list(output.rglob("slice_info.config"))
    if direct:
        return direct[0].read_text(encoding="utf-8", errors="replace")
    if zipfile.is_zipfile(gcode):
        with zipfile.ZipFile(gcode) as archive:
            for name in archive.namelist():
                if name.endswith("slice_info.config"):
                    return archive.read(name).decode("utf-8", "replace")
    return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _number(value: str):
    if value == "":
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if number.is_integer():
        return int(number)
    return number
