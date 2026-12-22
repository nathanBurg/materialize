"""Check the OrcaSlicer binary for missing host libraries.

Orca 2.4.2 from an extracted AppImage links these libraries and does not
bundle them. `ldd` reports each one as `not found` when the package is
absent. `slice` runs this check first so the failure names the apt package.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

from materialize.errors import CommandError

SKIP_ENV = "MATERIALIZE_SKIP_ORCA_PREFLIGHT"

# Debian 13 (trixie) and Ubuntu 24.04. libmspack0t64 is libmspack0 on
# Debian 12 and Ubuntu 22.04.
ORCA_LIBRARY_PACKAGES = {
    "libGLU.so.1": "libglu1-mesa",
    "libsoup-3.0.so.0": "libsoup-3.0-0",
    "libwebkit2gtk-4.1.so.0": "libwebkit2gtk-4.1-0",
    "libjavascriptcoregtk-4.1.so.0": "libjavascriptcoregtk-4.1-0",
    "libmspack.so.0": "libmspack0t64",
}

_SKIP_VALUES = {"1", "true", "yes", "on"}
_MISSING_LIB = re.compile(r"^\s*(\S+)\s+=>\s+not found\b", re.MULTILINE)


def preflight_skipped() -> bool:
    return os.environ.get(SKIP_ENV, "").strip().lower() in _SKIP_VALUES


def check_orca_libraries() -> dict:
    """Run `ldd` on the Orca binary and raise when a library is missing."""
    binary = locate_orca_binary()
    missing = missing_sonames(ldd_output(binary))
    if missing:
        raise CommandError(format_missing_libraries(binary, missing))
    return {"binary": str(binary), "missing": []}


def locate_orca_binary() -> Path:
    """Find the ELF `slice` will load.

    `ORCA_SLICER` may be the ELF, the `tools/orca-slicer.sh` wrapper, or a
    symlink to `AppRun`. The extracted binary is `bin/orca-slicer` under
    `ORCA_ROOT`, or next to `AppRun`.
    """
    from materialize.slice import orca_executable

    raw = orca_executable()
    configured = resolve_configured_path(raw)
    if configured is None:
        raise CommandError(missing_binary_message(raw))
    binary = find_slicer_elf(configured)
    if binary is None:
        raise CommandError(missing_binary_message(str(configured)))
    return binary


def resolve_configured_path(raw: str) -> Path | None:
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return candidate
    if os.path.sep in raw:
        return None
    found = shutil.which(raw)
    if found:
        return Path(found)
    return None


def find_slicer_elf(configured: Path) -> Path | None:
    candidates: list[Path] = []
    if is_elf(configured) and resolved_name(configured) == "orca-slicer":
        candidates.append(configured)
    env_root = os.environ.get("ORCA_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser() / "bin" / "orca-slicer")
    if configured.exists():
        candidates.append(configured.resolve().parent / "bin" / "orca-slicer")
    candidates.append(configured.parent / "bin" / "orca-slicer")
    if is_elf(configured):
        candidates.append(configured)
    seen: set[str] = set()
    for candidate in candidates:
        key = os.fspath(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file() and is_elf(candidate):
            return candidate
    return None


def is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def resolved_name(path: Path) -> str:
    try:
        return path.resolve().name
    except OSError:
        return path.name


def ldd_output(binary: Path) -> str:
    env = os.environ.copy()
    lib_path = bundled_library_path(binary)
    if lib_path:
        env["LD_LIBRARY_PATH"] = lib_path
    try:
        proc = subprocess.run(
            ["ldd", os.fspath(binary)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise CommandError("ldd was not found. Install the libc-bin package, then rerun preflight.") from exc
    text = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    if "not a dynamic executable" in text:
        raise CommandError(
            f"{binary} is not a dynamic executable. "
            "Point ORCA_SLICER at squashfs-root/bin/orca-slicer."
        )
    if proc.returncode != 0 and "not found" not in text:
        detail = text.strip() or f"exit {proc.returncode}"
        raise CommandError(f"ldd failed for {binary}: {detail[-2000:]}")
    return text


def bundled_library_path(binary: Path) -> str:
    """Match `tools/orca-slicer.sh`: `lib/orca-runtime` when present, then `bin`."""
    roots: list[Path] = []
    env_root = os.environ.get("ORCA_ROOT")
    if env_root:
        roots.append(Path(env_root).expanduser())
    if binary.name == "orca-slicer" and binary.parent.name == "bin":
        roots.append(binary.parent.parent)
    entries: list[str] = []
    seen_roots: set[Path] = set()
    seen_entries: set[str] = set()

    def add(entry: str) -> None:
        if entry and entry not in seen_entries:
            seen_entries.add(entry)
            entries.append(entry)

    for root in roots:
        try:
            key = root.resolve()
        except OSError:
            key = root
        if key in seen_roots:
            continue
        seen_roots.add(key)
        private = root / "lib" / "orca-runtime"
        bindir = root / "bin"
        if private.is_dir():
            add(os.fspath(private))
        if bindir.is_dir():
            add(os.fspath(bindir))
    for entry in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
        add(entry)
    return ":".join(entries)


def missing_sonames(text: str) -> list[str]:
    found: list[str] = []
    for match in _MISSING_LIB.finditer(text):
        name = match.group(1)
        if name not in found:
            found.append(name)
    return found


def format_missing_libraries(binary: Path, sonames: list[str]) -> str:
    lines = [f"OrcaSlicer at {binary} is missing shared libraries:"]
    packages: list[str] = []
    for soname in sonames:
        package = ORCA_LIBRARY_PACKAGES.get(soname)
        if package is None:
            lines.append(f"  {soname}: not found, and no apt package is mapped for this library")
            continue
        note = ""
        if soname == "libmspack.so.0":
            note = " (Debian 12 and Ubuntu 22.04 provide this library in libmspack0)"
        lines.append(f"  {soname}: install {package}{note}")
        if package not in packages:
            packages.append(package)
    if packages:
        lines.append("Install the packages, then slice again:")
        lines.append("  sudo apt-get install " + " ".join(packages))
    lines.append(f"Set {SKIP_ENV}=1 to skip this check on slice.")
    return "\n".join(lines)


def missing_binary_message(location: str) -> str:
    return (
        f"OrcaSlicer binary was not found ({location}). "
        "Set ORCA_SLICER to the extracted AppImage binary, "
        "for example squashfs-root/bin/orca-slicer. "
        "When ORCA_SLICER is tools/orca-slicer.sh or AppRun, "
        "set ORCA_ROOT to the extracted directory that contains bin/orca-slicer."
    )
