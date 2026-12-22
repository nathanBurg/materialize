"""Create a hardware project layout and an optional snapshot hook.

`init` writes parts, an assembly, a manual stub, `materialize.toml`, and
`.env.example`. `--hook` installs a post-commit hook that runs
`materialize snapshot` for that checkout. The hook is the continual-learning
opt-in: every commit becomes a progress-history snapshot.
"""

import subprocess
from pathlib import Path

from materialize.errors import CommandError
from materialize.snapshot.gitio import hook_script, is_materialize_hook

GITIGNORE = """\
.env
data/
jobs/
pulled/
*.gcode.3mf
__pycache__/
"""


def init_project(args) -> dict:
    root = Path(args.directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    part = _segment(getattr(args, "part", None) or "clip", "part")
    assembly = _segment(getattr(args, "assembly", None) or "rig", "assembly")
    backend = (getattr(args, "backend", None) or "local").strip().lower()
    created = []
    created += _write_part(root, part)
    created += _write_assembly(root, assembly, part)
    created += _merge_gitignore(root)
    created += _write_agents(root, part, assembly)
    config_path = root / "materialize.toml"
    storage = _write_storage(args, backend, config_path)
    created.append(str(config_path))
    hook = None
    if getattr(args, "hook", False):
        hook = install_project_hook(root)
    return {
        "path": str(root),
        "part": part,
        "assembly": assembly,
        "backend": storage.get("backend") or backend,
        "config": storage["path"],
        "created": created,
        "hook": hook,
    }


def install_project_hook(root: Path) -> dict:
    """Install the snapshot post-commit hook. A foreign hook is left in place."""
    _ensure_git(root)
    from materialize.snapshot.gitio import hooks_directory

    hook = hooks_directory(root) / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    if hook.exists():
        current = hook.read_text(errors="replace")
        if not is_materialize_hook(current):
            raise CommandError("post-commit hook already exists and is not a materialize snapshot hook")
        if "--config" in current:
            return {
                "hook": str(hook),
                "kept": True,
                "command": "materialize snapshot --repo <checkout> --commit HEAD --config",
            }
    hook.write_text(hook_script(with_config=False))
    hook.chmod(0o755)
    return {"hook": str(hook), "command": "materialize snapshot --repo <checkout> --commit HEAD"}


def _write_storage(args, backend: str, path: Path) -> dict:
    """Keep an existing [storage] table unless --force. Missing keys are filled."""
    from materialize.config import configure_storage

    if path.is_file() and not getattr(args, "force", False):
        preserved = _fill_missing_storage(path, args)
        if preserved is not None:
            return preserved
    return configure_storage(_storage_args(args, backend, path))


def _fill_missing_storage(path: Path, args) -> dict | None:
    import tomllib

    from materialize.config import DEFAULT_PREFIXES, render_toml

    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    storage = document.get("storage")
    if not isinstance(storage, dict):
        return None
    changed = False

    conflicts = []
    for key in ("backend", "bucket", "account_id", "endpoint", "region", "root"):
        given = _flag(args, key)
        if given is None:
            continue
        current = storage.get(key)
        current_text = str(current).strip() if current is not None else ""
        if current_text and current_text != given:
            conflicts.append(f"{key} is {current_text!r}, not {given!r}")
    prefixes = storage.get("prefixes") if isinstance(storage.get("prefixes"), dict) else {}
    snapshots = _flag(args, "snapshots_prefix")
    current_snapshots = _saved_prefix(storage, prefixes, "snapshots")
    if snapshots and current_snapshots and current_snapshots != snapshots:
        conflicts.append(f"snapshots prefix is {current_snapshots!r}, not {snapshots!r}")
    if conflicts:
        raise CommandError(
            "storage is already set (" + "; ".join(conflicts) + "); pass --force to replace it"
        )

    def fill(key: str, value) -> None:
        nonlocal changed
        current = storage.get(key)
        if current is None or (isinstance(current, str) and not current.strip()):
            if value is None or (isinstance(value, str) and not str(value).strip()):
                return
            storage[key] = value
            changed = True

    fill("backend", _flag(args, "backend") or "local")
    fill("bucket", getattr(args, "bucket", None))
    fill("account_id", getattr(args, "account_id", None))
    fill("endpoint", getattr(args, "endpoint", None))
    fill("region", getattr(args, "region", None))
    fill("root", getattr(args, "root", None) or "data/store")
    prefixes = storage.get("prefixes") if isinstance(storage.get("prefixes"), dict) else {}
    for name, default in DEFAULT_PREFIXES.items():
        if str(prefixes.get(name) or "").strip():
            continue
        given = getattr(args, f"{name}_prefix", None)
        legacy = str(storage.get(f"{name}_prefix") or "").strip()
        prefixes[name] = str(given).strip() if given else (legacy or default)
        changed = True
    if prefixes != storage.get("prefixes"):
        storage["prefixes"] = prefixes
        changed = True
    document["storage"] = storage
    if changed:
        path.write_text(render_toml(document), encoding="utf-8")
    return {
        "path": str(path),
        "backend": storage.get("backend") or "",
        "bucket": storage.get("bucket") or "",
        "preserved": True,
    }


def _saved_prefix(storage: dict, prefixes: dict, name: str) -> str:
    """The prefix init must not override. The table wins, then the legacy key."""
    current = str(prefixes.get(name) or "").strip()
    if current:
        return current
    return str(storage.get(f"{name}_prefix") or "").strip()


def _storage_args(args, backend: str, path: Path):
    class _Args:
        pass

    storage = _Args()
    storage.backend = backend
    storage.bucket = getattr(args, "bucket", None)
    storage.account_id = getattr(args, "account_id", None)
    storage.endpoint = getattr(args, "endpoint", None)
    storage.region = getattr(args, "region", None)
    storage.root = getattr(args, "root", None) or "data/store"
    storage.file = path
    storage.non_interactive = True
    storage.parts_prefix = None
    storage.runs_prefix = None
    storage.snapshots_prefix = getattr(args, "snapshots_prefix", None)
    storage.history_prefix = None
    storage.logs_prefix = None
    storage.artifacts_backend = getattr(args, "artifacts_backend", None)
    storage.artifacts_root = getattr(args, "artifacts_root", None)
    storage.artifacts_bucket = getattr(args, "artifacts_bucket", None)
    storage.no_artifacts = bool(getattr(args, "no_artifacts", False))
    storage.history_backend = getattr(args, "history_backend", None)
    storage.history_root = getattr(args, "history_root", None)
    storage.history_bucket = getattr(args, "history_bucket", None)
    storage.no_history = bool(getattr(args, "no_history", False))
    return storage


def _write_part(root: Path, part: str) -> list[str]:
    path = root / "parts" / part / "part.py"
    body = f'''"""Parametric part {part}.

Edit make_part. The name stays PART_NAME so build and publish can find it.
"""

from build123d import Box

PART_NAME = "{part}"


def make_part(size: float = 20.0):
    if size <= 0:
        raise ValueError("size must be positive")
    return Box(size, size, size)
'''
    return _write_text(path, body)


def _write_assembly(root: Path, assembly: str, part: str) -> list[str]:
    module = root / "assemblies" / assembly / "assembly.py"
    body = f'''"""Assembly {assembly}.

One plate holds the parts that mate into this assembly. Do not pack unrelated
parts onto that plate just to fill the bed.
"""

from build123d import Box, Color, Compound

PART_NAME = "{assembly}"


def make_assembly(size: float = 20.0):
    if size <= 0:
        raise ValueError("size must be positive")
    solid = Box(size, size, size)
    solid.label = "{part}"
    solid.color = Color("#e08a3c")
    return Compound(children=[solid], label=PART_NAME)
'''
    written = _write_text(module, body)
    manual = root / "assemblies" / assembly / "manual" / "manual.md"
    written += _write_text(manual, _manual(assembly, part))
    provenance = root / "assemblies" / assembly / "manual" / "provenance.json"
    written += _write_text(
        provenance,
        "{\n"
        f'  "assembly": "{assembly}",\n'
        '  "cad_sha": "",\n'
        f'  "assembly_module": "assemblies/{assembly}/assembly.py",\n'
        '  "steps": ["1"],\n'
        '  "generator": "manual"\n'
        "}\n",
    )
    return written


def _manual(assembly: str, part: str) -> str:
    return f"""# {assembly}

The manual is the source of truth for plate grouping and assembly order.
Update it in the same change as the CAD.

## Plates

Plates group parts that mate into one assembly. Do not pack a plate just to fill the bed.

| Plate | Assembly | Parts |
| --- | --- | --- |
| 01 | {assembly} | {part} |

## Steps

### 1. Place {part}

- parts: {part}
- fasteners: none
- tools: none
- glue: none
- inserts: none
- new: {part}
- insertion: +Z

## Fasteners

none

## Tools

none
"""


def _write_agents(root: Path, part: str, assembly: str) -> list[str]:
    text = f"""# Agents

Storage has two modes.

1. Artifact store: `publish` and `pull` for parts, assemblies, and slices.
2. Progress history: `snapshot` after each commit, plus trajectory logs.

```bash
python -m materialize doctor
python -m materialize build parts/{part}/part.py --out jobs/{part}
python -m materialize approve jobs/{part} design
python -m materialize slice jobs/{part}
python -m materialize approve jobs/{part} slice
python -m materialize publish jobs/{part}
python -m materialize snapshot
python -m materialize ls
python -m materialize pull {part} --sha "$SHA" --out pulled/{part}
python -m materialize pull --snapshot "$SHA" --out pulled/snapshot
python -m materialize check parts/{part}/part.py
# Optional after printer setup and confirmation that the bed is clear
python -m materialize print jobs/{part}
python -m materialize view jobs
```

`build` and `approve` require `materialize check` to pass for the module hash.

Do not put secrets in `materialize.toml`. Do not publish a dirty tree without
`--allow-dirty`. Do not overwrite an object with different bytes. `pull`
checks sha256 and fails on a mismatch.

The assembly manual under `assemblies/{assembly}/manual/` is the source of
truth for plate grouping and order. Keep it matched to the CAD.

Purchased parts (cameras, ribbons, bearings, rings, inserts) need a named
keep-out in the all-pairs interference test before a pocket is cut.
Heat-set inserts use a `heat_set_insert` boss: hole diameter, insert depth
plus about 1 mm of melt, a boss at least 1.5 times the insert outside
diameter across, and a center dimple.

Seats, mates, and datums get their own tests. Those tests do not reuse the
code that built the feature.

Get a pass from an independent reviewer agent before calling the work ready. Do not
merge unless the owner says so.
"""
    return _write_text(root / "AGENTS.md", text)


def _flag(args, name: str) -> str | None:
    value = getattr(args, name, None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _merge_gitignore(root: Path) -> list[str]:
    """Create .gitignore, or append the entries that are not already there."""
    path = root / ".gitignore"
    wanted = [line for line in GITIGNORE.splitlines() if line.strip()]
    if not path.exists():
        path.write_text(GITIGNORE if GITIGNORE.endswith("\n") else GITIGNORE + "\n", encoding="utf-8")
        return [str(path)]
    current = path.read_text(encoding="utf-8")
    present = set(current.splitlines())
    missing = [line for line in wanted if line not in present]
    if not missing:
        return []
    body = current
    if body and not body.endswith("\n"):
        body += "\n"
    path.write_text(body + "\n".join(missing) + "\n", encoding="utf-8")
    return [str(path)]


def _write_text(path: Path, text: str) -> list[str]:
    if path.exists():
        return []
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return [str(path)]


def _ensure_git(root: Path) -> None:
    if (root / ".git").exists():
        return
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)


def _segment(value: str, label: str) -> str:
    text = value.strip()
    if not text or "/" in text or "\\" in text or text in {".", ".."}:
        raise CommandError(f"invalid {label} {value!r}")
    return text
