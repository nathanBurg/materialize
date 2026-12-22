"""Flatten OrcaSlicer system profiles so a headless CLI run gets every inherited key.

Orca 2.4.2 does not resolve `inherits` for files passed with --load-settings or
--load-filaments, so unflattened leaves slice with built-in defaults
(200x200 bed, 2 mm3/s volumetric limit, filament density 0).

Usage:
  python tools/flatten_profiles.py <orca resources/profiles/BBL> <out dir> <machine> <process> <filament> [--provenance]
  python tools/flatten_profiles.py derive-structural <profiles/orca dir>

`--provenance` records the source preset and the inherits chain on
`materialize_provenance`. The value is a string. Orca ignores unknown string
keys. An object would abort JSON loading, so the record stays a string.

`derive-structural` copies the flattened official 0.20 mm standard process
(the process the P1S machine selects) and applies the instrument-part
overrides. It does not rename an X1C machine profile.
"""

import json
import sys
from pathlib import Path

ORCA_VERSION = "2.4.2"
STRUCTURAL_NAME = "0.20mm Structural @BBL P1S"
STANDARD_NAME = "0.20mm Standard @BBL X1C"
P1S_MACHINE = "Bambu Lab P1S 0.4 nozzle"

STRUCTURAL_OVERRIDES = {
    "wall_loops": "6",
    "top_shell_layers": "6",
    "top_shell_thickness": "1.2",
    "bottom_shell_layers": "6",
    "bottom_shell_thickness": "1.2",
    "sparse_infill_density": "50%",
    "sparse_infill_pattern": "gyroid",
    "skeleton_infill_density": "50%",
    "skin_infill_density": "50%",
    "only_one_wall_top": "0",
}


def index(root: Path, kind: str) -> dict:
    out = {}
    for path in (root / kind).glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if "name" in data:
            out[data["name"]] = data
    return out


def resolve(name: str, table: dict) -> tuple[dict, list[str]]:
    chain: list[str] = []

    def walk(current: str) -> dict:
        data = table[current]
        parent = data.get("inherits")
        merged = walk(parent) if parent else {}
        chain.append(current)
        merged.update(data)
        merged.pop("inherits", None)
        return merged

    return walk(name), chain


def _flat(value) -> str:
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    if value is None:
        return "unset"
    return str(value)


def provenance_text(kind: str, name: str, chain: list[str], data: dict) -> str:
    text = (
        f"OrcaSlicer {ORCA_VERSION} source preset \"{name}\" ({kind}); "
        f"inherits {' > '.join(chain)}."
    )
    if kind == "machine":
        text += (
            f" nozzle_type {_flat(data.get('nozzle_type'))}."
            f" scan_first_layer {_flat(data.get('scan_first_layer'))}."
            f" support_chamber_temp_control {_flat(data.get('support_chamber_temp_control'))}."
            f" default_print_profile {_flat(data.get('default_print_profile'))}."
            f" default_filament_profile {_flat(data.get('default_filament_profile'))}."
        )
    elif kind == "filament":
        text += f" filament_density {_flat(data.get('filament_density'))}."
    return text


def write_profile(out: Path, kind: str, name: str, data: dict) -> Path:
    target = out / kind / f"{name}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(target)
    return target


def flatten_one(root: Path, out: Path, kind: str, name: str, machine: str, with_provenance: bool) -> dict:
    merged, chain = resolve(name, index(root, kind))
    merged["name"] = name
    merged["instantiation"] = "true"
    leaf = index(root, kind)[name]
    merged["compatible_printers"] = list(leaf.get("compatible_printers", [])) + [machine, ""]
    merged.pop("compatible_printers_condition", None)
    if with_provenance:
        merged["materialize_provenance"] = provenance_text(kind, name, chain, merged)
    write_profile(out, kind, name, merged)
    return merged


def derive_structural(profiles: Path) -> Path:
    source = profiles / "process" / f"{STANDARD_NAME}.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    if data.get("name") != STANDARD_NAME:
        raise SystemExit(f"{source} is not {STANDARD_NAME}")
    data.update(STRUCTURAL_OVERRIDES)
    data["name"] = STRUCTURAL_NAME
    data["instantiation"] = "true"
    data["type"] = "process"
    data["from"] = "system"
    data["compatible_printers"] = [P1S_MACHINE, ""]
    data.pop("inherits", None)
    data["description"] = (
        "Stiff instrument preset for the Bambu Lab P1S. Six walls, 1.2 mm top and bottom shells, "
        "50% gyroid. Derived from the official 0.20 mm standard process that the P1S machine selects. "
        "The upstream Strength preset is a different profile (six walls, 25% infill) and is not this file."
    )
    overrides = ", ".join(f"{key}={value}" for key, value in STRUCTURAL_OVERRIDES.items())
    data["materialize_provenance"] = (
        f"OrcaSlicer {ORCA_VERSION}. Derived for materialize from flattened source preset "
        f"\"{STANDARD_NAME}\", which is default_print_profile of \"{P1S_MACHINE}\" and lists that "
        f"machine in compatible_printers. Not an upstream leaf and not a renamed X1C machine profile. "
        f"Overrides: {overrides}."
    )
    return write_profile(profiles, "process", STRUCTURAL_NAME, data)


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "derive-structural":
        if len(argv) != 3:
            raise SystemExit("usage: flatten_profiles.py derive-structural <profiles/orca dir>")
        derive_structural(Path(argv[2]))
        return 0
    with_provenance = "--provenance" in argv
    args = [arg for arg in argv[1:] if arg != "--provenance"]
    if len(args) != 5:
        raise SystemExit(
            "usage: flatten_profiles.py <orca resources/profiles/BBL> <out dir> "
            "<machine> <process> <filament> [--provenance]"
        )
    root, out = Path(args[0]), Path(args[1])
    machine, process, filament = args[2], args[3], args[4]
    for kind, name in (("machine", machine), ("process", process), ("filament", filament)):
        flatten_one(root, out, kind, name, machine, with_provenance)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
