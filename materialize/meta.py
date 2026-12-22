"""Versions and content hashes recorded next to a published part."""

import hashlib
import os
import subprocess
from pathlib import Path

PINNED_ORCA = "2.4.2"


def repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "profiles").is_dir():
            return parent
    return Path.cwd()


def git_sha() -> str:
    forced = os.environ.get("MATERIALIZE_GIT_SHA")
    if forced:
        return forced
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root(),
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return "unknown"
    return out.strip() or "unknown"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


# Flattened Orca 2.4.2 presets. The default is the X1 Carbon.
# P1S reuses the official 0.20 mm standard process and Bambu PLA Basic
# filament. Those leaves already list the P1S 0.4 nozzle. They are not copies.
PRESETS = {
    "x1c": {
        "machine": "Bambu Lab X1 Carbon 0.4 nozzle",
        "process": "0.20mm Standard @BBL X1C",
        "filament": "Bambu PLA Basic @BBL X1C",
    },
    "a1": {
        "machine": "Bambu Lab A1 0.4 nozzle",
        "process": "0.20mm Standard @BBL A1",
        "filament": "Bambu PLA Basic @BBL A1",
    },
    "p1s": {
        "machine": "Bambu Lab P1S 0.4 nozzle",
        "process": "0.20mm Standard @BBL X1C",
        "filament": "Bambu PLA Basic @BBL X1C",
    },
}

# Registered process and filament leaves for each printer. Keys are what
# MATERIALIZE_PROCESS, MATERIALIZE_FILAMENT, and print_spec() accept.
PROCESS_VARIANTS = {
    "x1c": {"standard": "0.20mm Standard @BBL X1C"},
    "a1": {"standard": "0.20mm Standard @BBL A1"},
    "p1s": {
        "standard": "0.20mm Standard @BBL X1C",
        "structural": "0.20mm Structural @BBL P1S",
    },
}

FILAMENT_VARIANTS = {
    "x1c": {"bambulab-pla-basic": "Bambu PLA Basic @BBL X1C"},
    "a1": {"bambulab-pla-basic": "Bambu PLA Basic @BBL A1"},
    "p1s": {
        "bambulab-pla-basic": "Bambu PLA Basic @BBL X1C",
        "generic-pla": "Generic PLA",
    },
}


def profiles_dir() -> Path:
    env = os.environ.get("MATERIALIZE_PROFILES")
    if env:
        return Path(env)
    candidate = repo_root() / "profiles" / "orca"
    if candidate.is_dir():
        return candidate
    raise FileNotFoundError("set MATERIALIZE_PROFILES to the pinned Orca profiles")


def active_preset() -> str:
    preset = os.environ.get("MATERIALIZE_PRINTER", "x1c").strip().lower()
    if preset not in PRESETS:
        known = ", ".join(sorted(PRESETS))
        raise FileNotFoundError(f"unknown MATERIALIZE_PRINTER '{preset}'. Use one of: {known}")
    return preset


def resolve_profile_names(spec=None) -> dict[str, str]:
    """Leaf names for this slice.

    The preset supplies the default. `MATERIALIZE_PROCESS` and
    `MATERIALIZE_FILAMENT` select a registered variant. When those are unset,
    `spec` (from print.json) can name the same variant or the leaf itself.
    `MATERIALIZE_ORCA_*` replaces one leaf name after that and always wins.
    """
    preset = active_preset()
    names = dict(PRESETS[preset])
    process_env = (os.environ.get("MATERIALIZE_PROCESS") or "").strip()
    filament_env = (os.environ.get("MATERIALIZE_FILAMENT") or "").strip()
    if process_env:
        names["process"] = _variant(preset, "process", process_env)
    elif spec is not None and getattr(spec, "process", None):
        names["process"] = _variant(preset, "process", spec.process)
    if filament_env:
        names["filament"] = _variant(preset, "filament", filament_env)
    elif spec is not None and getattr(spec, "filament", None):
        names["filament"] = _variant(preset, "filament", spec.filament)
    for key, env_name in (
        ("machine", "MATERIALIZE_ORCA_MACHINE"),
        ("process", "MATERIALIZE_ORCA_PROCESS"),
        ("filament", "MATERIALIZE_ORCA_FILAMENT"),
    ):
        override = os.environ.get(env_name)
        if override:
            names[key] = override
    return names


def profile_names() -> dict[str, str]:
    """Profile leaf names with no part spec. See `resolve_profile_names`."""
    return resolve_profile_names(None)


def profile_paths(root: Path | None = None, names: dict | None = None) -> dict[str, Path]:
    base = root or profiles_dir()
    chosen = names or profile_names()
    return {
        "machine": base / "machine" / f"{chosen['machine']}.json",
        "process": base / "process" / f"{chosen['process']}.json",
        "filament": base / "filament" / f"{chosen['filament']}.json",
    }


def profile_records(root: Path | None = None) -> dict[str, dict[str, str]]:
    records = {}
    for kind, path in profile_paths(root).items():
        if not path.is_file():
            raise FileNotFoundError(f"missing pinned profile {path}")
        records[kind] = {"name": path.stem, "sha256": sha256_file(path)}
    return records


def profile_hashes(root: Path | None = None) -> dict[str, str]:
    return {kind: record["sha256"] for kind, record in profile_records(root).items()}


def printer_key(names: dict | None = None) -> str:
    """Path segment for the active preset.

    A registered process or filament variant stays on the printer key.
    An arbitrary `MATERIALIZE_ORCA_*` machine name uses a slug, as before.
    """
    preset = active_preset()
    chosen = names or profile_names()
    if _registered(preset, chosen):
        return preset
    return _slug(chosen["machine"])


def _variant(preset: str, kind: str, token: str) -> str:
    table = PROCESS_VARIANTS if kind == "process" else FILAMENT_VARIANTS
    options = table.get(preset, {})
    token = token.strip()
    if token in options:
        return options[token]
    if token in set(options.values()):
        return token
    known = ", ".join(sorted(options)) or "(none)"
    raise FileNotFoundError(f"unknown {kind} '{token}' for printer '{preset}'. Use one of: {known}")


def _registered(preset: str, names: dict) -> bool:
    base = PRESETS.get(preset)
    if base is None or names.get("machine") != base["machine"]:
        return False
    processes = set(PROCESS_VARIANTS.get(preset, {}).values())
    filaments = set(FILAMENT_VARIANTS.get(preset, {}).values())
    return names.get("process") in processes and names.get("filament") in filaments


def _slug(value: str) -> str:
    cleaned = []
    for ch in value.lower():
        if ch.isalnum():
            cleaned.append(ch)
        elif cleaned and cleaned[-1] != "-":
            cleaned.append("-")
    return "".join(cleaned).strip("-") or "printer"


def tool_versions() -> dict[str, str]:
    versions = {
        "orca": os.environ.get("ORCA_SLICER_VERSION", PINNED_ORCA),
        "git_sha": git_sha(),
    }
    try:
        import importlib.metadata as metadata

        versions["build123d"] = metadata.version("build123d")
    except Exception:
        versions["build123d"] = "unknown"
    return versions


def bed_type() -> str:
    return os.environ.get("MATERIALIZE_BED_TYPE", "Textured PEI Plate")
