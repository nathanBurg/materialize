#!/usr/bin/env bash
# Full pre-review check: Rust tests and clippy, pytest (including slow tests),
# and example slices. Requires uv, Python 3.12, cargo, CalculiX (ccx), a
# loadable gmsh Python module, and OrcaSlicer 2.4.2 (ORCA_SLICER). ccx, gmsh,
# and ORCA_SLICER are validated before pytest so the real P1S tests and clamp
# FEA cannot skip. cargo runs first so test_print and test_probe see the
# printer binaries.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

if ! command -v uv >/dev/null 2>&1; then
  echo "scripts/check-local.sh needs uv. Install it from https://docs.astral.sh/uv/" >&2
  exit 1
fi

if [[ ! -x .venv/bin/python ]]; then
  uv venv --python 3.12 .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

pyver="$(python -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if [[ "$pyver" != "3.12" ]]; then
  echo "scripts/check-local.sh expects Python 3.12 in .venv (found $pyver)." >&2
  echo "Recreate it with: uv venv --python 3.12 .venv" >&2
  exit 1
fi

uv pip install -e ".[dev]"

missing=()
if ! command -v ccx >/dev/null 2>&1; then
  missing+=("calculix-ccx (ccx on PATH) for FEA tests")
fi

if ! python -c 'import gmsh'; then
  missing+=("gmsh (Python module must import, including native libs) for FEA tests")
fi

resolve_orca() {
  local candidate=""
  if [[ -n "${ORCA_SLICER:-}" ]]; then
    candidate="$ORCA_SLICER"
  elif [[ -f /opt/orca/AppRun && -x /opt/orca/AppRun ]]; then
    candidate="/opt/orca/AppRun"
  elif command -v orca-slicer >/dev/null 2>&1; then
    candidate="$(command -v orca-slicer)"
  fi
  if [[ -z "$candidate" || ! -f "$candidate" || ! -x "$candidate" ]]; then
    return 1
  fi
  if command -v realpath >/dev/null 2>&1; then
    ORCA_SLICER="$(realpath "$candidate")"
  else
    ORCA_SLICER="$candidate"
  fi
  export ORCA_SLICER
}

if ! resolve_orca; then
  missing+=("ORCA_SLICER (OrcaSlicer 2.4.2) for slicing")
fi

# Prefer a rustup toolchain pin so the script works when no default is set.
if cargo +stable --version >/dev/null 2>&1; then
  cargo_bin=(cargo +stable)
elif cargo --version >/dev/null 2>&1; then
  cargo_bin=(cargo)
else
  cargo_bin=()
  missing+=("cargo, to build printer binaries and run Rust tests")
fi

if [[ ${#missing[@]} -gt 0 ]]; then
  echo "scripts/check-local.sh cannot start the full suite. Install:" >&2
  for item in "${missing[@]}"; do
    echo "  - $item" >&2
  done
  echo "GitHub CI is only a fast unit-test gate. This script is required before review." >&2
  exit 1
fi

echo "==> cargo test"
"${cargo_bin[@]}" test --locked --workspace
echo "==> cargo build printer binaries"
"${cargo_bin[@]}" build --locked -p materialize-printer-cli -p materialize-gateway
echo "==> cargo clippy"
"${cargo_bin[@]}" clippy --locked --workspace --all-targets -- -D warnings

work="$(mktemp -d "${TMPDIR:-/tmp}/materialize-check.XXXXXX")"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

echo "==> pytest (including slow tests)"
python -m pytest --junitxml="$work/pytest.xml"

python - "$work/pytest.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

path = sys.argv[1]
required = {
    "test_real_p1s_slice",
    "test_real_p1s_slice_finds_the_off_center_hole",
}
root = ET.parse(path).getroot()
seen = {}
for case in root.iter("testcase"):
    name = case.get("name") or ""
    if name not in required:
        continue
    skipped = case.find("skipped") is not None
    failed = case.find("failure") is not None or case.find("error") is not None
    seen[name] = (skipped, failed)

missing = required - set(seen)
if missing:
    print("required P1S tests were not collected: " + ", ".join(sorted(missing)), file=sys.stderr)
    sys.exit(1)
skipped = [name for name, (was_skipped, _) in seen.items() if was_skipped]
if skipped:
    print(
        "required P1S tests skipped: "
        + ", ".join(sorted(skipped))
        + ". Set ORCA_SLICER to a working OrcaSlicer 2.4.2 binary.",
        file=sys.stderr,
    )
    sys.exit(1)
failed = [name for name, (_, was_failed) in seen.items() if was_failed]
if failed:
    print("required P1S tests failed: " + ", ".join(sorted(failed)), file=sys.stderr)
    sys.exit(1)
PY

slice_one() {
  local job="$1"
  if ! out=$(python -m materialize slice "$job"); then
    printf '%s\n' "$out" >&2
    exit 1
  fi
  printf '%s\n' "$out"
  test -s "$job/job.gcode.3mf"
  python -c "import json,sys; payload=json.loads(sys.argv[1]); grams=float(payload['estimated_grams'] or 0); raise SystemExit(0 if grams > 0 else 1)" "$out"
}

echo "==> slice examples"
for part in stage_clip calibration_cube cam3_mount slide_clip; do
  python -m materialize build "examples/$part/part.py" --out "$work/$part"
  python -m materialize approve "$work/$part" design
  slice_one "$work/$part"
done

MATERIALIZE_PRINTER=p1s python -m materialize build examples/heatset_boss/part.py --out "$work/heatset_boss"
python -m materialize approve "$work/heatset_boss" design
if ! out=$(python -m materialize slice "$work/heatset_boss"); then
  printf '%s\n' "$out" >&2
  exit 1
fi
printf '%s\n' "$out"
test -s "$work/heatset_boss/job.gcode.3mf"
python -c "import json,sys; payload=json.loads(sys.argv[1]); grams=float(payload['estimated_grams'] or 0); seconds=float(payload['estimated_seconds'] or 0); raise SystemExit(0 if grams > 0 and seconds > 0 and payload.get('printer') == 'p1s' else 1)" "$out"
python -m materialize verify-bosses "$work/heatset_boss"

echo "==> scripts/check-local.sh passed"
