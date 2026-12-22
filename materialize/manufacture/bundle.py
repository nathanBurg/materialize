"""Build a machining bundle and store it next to the print artifacts.

The geometry file and the manifest land in ``<out>/manufacture/``. When a
store is passed, the same bytes go to
``parts/<git-sha>/<design-id>/manufacture/<geometry-sha256[:12]>/``.
The geometry key is immutable. The manifest may be replaced, because its
generation time and warnings describe that same geometry.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from materialize.build import load_module
from materialize.glb import atomic_write, dump_json
from materialize.manufacture.checks import CheckWarning, check_cnc, check_plate
from materialize.manufacture.dxf_export import write_profile_dxf
from materialize.manufacture.errors import ManufactureError
from materialize.manufacture.geometry import analyze_plate, geometry_summary, require_one_solid
from materialize.manufacture.manifest import SCHEMA_VERSION, validate_manifest
from materialize.manufacture.rules import Rules, load_rules
from materialize.manufacture.spec import ProcessSpec, spec_from_module
from materialize.manufacture.step_export import export_step_solid, normalize_schema
from materialize.meta import git_sha, sha256_bytes
from materialize.storage import storage_from_env


@dataclass(frozen=True)
class Bundle:
    directory: Path
    geometry_path: Path
    manifest_path: Path
    manifest: dict
    warnings: tuple[CheckWarning, ...]
    prefix: str

    def to_dict(self) -> dict:
        return {
            "design_id": self.manifest["design_id"],
            "design_version": self.manifest["design_version"],
            "process": self.manifest["process"],
            "out": str(self.directory.parent),
            "bundle": str(self.directory),
            "files": sorted(path.name for path in (self.geometry_path, self.manifest_path)),
            "warnings": [warning.to_json() for warning in self.warnings],
            "stored": bool(self.prefix),
            "prefix": self.prefix,
            "units": "mm",
            "volume_mm3": self.manifest["geometry"]["volume_mm3"],
            "step_schema": self.manifest["step_schema"],
        }


def export_bundle(
    part,
    spec: ProcessSpec,
    out_dir: Path,
    *,
    rules: Rules | None = None,
    schema: str = "AP214",
    generated_at: datetime | None = None,
    store=None,
    source_git_sha: str | None = None,
) -> Bundle:
    if not isinstance(spec, ProcessSpec):
        raise ManufactureError("process spec must be a ProcessSpec")
    if not spec.design_id:
        raise ManufactureError("process spec needs a design_id")
    rules = rules or load_rules()
    schema = normalize_schema(schema)
    if spec.process == "plate_cutting" and schema != "AP214":
        raise ManufactureError("STEP schema applies to cnc_milling only")

    directory = Path(out_dir) / "manufacture"
    directory.mkdir(parents=True, exist_ok=True)
    if spec.process == "cnc_milling":
        geometry_name = "model.step"
        role = "solid"
        solid = require_one_solid(part)
        warnings = _safe_checks(lambda: check_cnc(solid, spec, rules))
        written_schema = export_step_solid(solid, directory / geometry_name, schema, spec.design_id)
        _remove_stale(directory, geometry_name)
    elif spec.process == "plate_cutting":
        geometry_name = "profile.dxf"
        role = "profile"
        written_schema = None
        solid, profile = analyze_plate(part, spec.stock_thickness_mm, rules)
        warnings = _safe_checks(lambda: check_plate(profile, spec, rules))
        write_profile_dxf(profile, directory / geometry_name)
        _remove_stale(directory, geometry_name)
    else:
        raise ManufactureError(f"unknown process {spec.process}")

    geometry_path = directory / geometry_name
    data = geometry_path.read_bytes()
    resolved_git = source_git_sha if source_git_sha is not None else git_sha()
    manifest = {
        "schema": SCHEMA_VERSION,
        "generated_at": _stamp(generated_at),
        "design_id": spec.design_id,
        "design_version": spec.design_version or resolved_git,
        "git_sha": resolved_git,
        "process": spec.process,
        "material": spec.material,
        "stock_thickness_mm": spec.stock_thickness_mm,
        "finish": spec.finish,
        "units": "mm",
        "step_schema": written_schema,
        "geometry": geometry_summary(solid),
        "features": spec.features(),
        "warnings": [warning.to_json() for warning in warnings],
        "files": {
            geometry_name: {
                "sha256": sha256_bytes(data),
                "bytes": len(data),
                "role": role,
            }
        },
    }
    validate_manifest(manifest)
    manifest_path = directory / "manifest.json"
    manifest_bytes = dump_json(manifest)
    atomic_write(manifest_path, manifest_bytes)
    prefix = ""
    if store is not None:
        prefix = store_bundle(store, resolved_git, spec.design_id, geometry_name, data, manifest_bytes)
    return Bundle(directory, geometry_path, manifest_path, manifest, warnings, prefix)


def store_bundle(store, source_git_sha: str, design_id: str, geometry_name: str, geometry: bytes, manifest: bytes) -> str:
    """Put the bundle through the versioned uploader.

    The geometry object is content-addressed and is not replaced by different
    bytes. The manifest at that prefix is the description of those bytes, so
    a later run may refresh its timestamp and warnings.
    """
    digest = sha256_bytes(geometry)
    from materialize.config import configured_prefix

    parts = configured_prefix("parts").strip("/")
    prefix = f"{parts}/{_token(source_git_sha)}/{_token(design_id)}/manufacture/{digest[:12]}"
    geometry_key = f"{prefix}/{geometry_name}"
    current = store.read(geometry_key)
    if current is not None and sha256_bytes(current) != digest:
        raise ManufactureError(f"{geometry_key} already exists with different content")
    store.put(geometry_key, geometry)
    store.put(f"{prefix}/manifest.json", manifest)
    return prefix


def run_manufacture(module_path: Path, out: Path, params: dict, rules_path: Path | None, schema: str | None) -> dict:
    module = load_module(Path(module_path))
    if not hasattr(module, "make_part"):
        raise ManufactureError(f"{module_path} must define make_part")
    try:
        part = module.make_part(**params)
    except TypeError as exc:
        raise ManufactureError(f"make_part rejected params: {exc}") from exc
    spec = spec_from_module(module, params)
    bundle = export_bundle(
        part,
        spec,
        out,
        rules=load_rules(rules_path),
        schema=schema or "AP214",
        store=storage_from_env(),
    )
    return bundle.to_dict()


def _safe_checks(run) -> tuple[CheckWarning, ...]:
    """Run sanity checks. A crash becomes a warning so the geometry still exports."""
    try:
        return tuple(run())
    except Exception as exc:
        return (
            CheckWarning(
                code="check.failed",
                message=f"sanity check failed and was skipped: {exc}",
                detail={"error_type": type(exc).__name__},
            ),
        )


def _remove_stale(directory: Path, keep: str) -> None:
    for name in ("model.step", "profile.dxf"):
        if name != keep:
            path = directory / name
            if path.is_file():
                path.unlink()


def _stamp(when: datetime | None) -> str:
    if when is None:
        when = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _token(value: str) -> str:
    cleaned = []
    for char in str(value):
        if char.isalnum() or char in "-_.":
            cleaned.append(char)
        elif cleaned and cleaned[-1] != "-":
            cleaned.append("-")
    return "".join(cleaned).strip("-") or "part"
