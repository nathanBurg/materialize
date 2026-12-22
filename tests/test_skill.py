"""An agent that only has the skill can turn on both stores and round-trip them."""

import json
import os
import shlex
import subprocess
from pathlib import Path

from materialize.cli import main

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "materialize" / "SKILL.md"


def test_skill_states_the_rules_and_the_playbook():
    text = SKILL.read_text(encoding="utf-8")
    assert "docs/playbook.md" in text
    assert "FUNCTIONS" in text
    assert "overbuilt" in text
    assert "--allow-dirty" in text
    assert "sha256" in text
    assert "different bytes" in text
    assert "--artifacts-root" in text
    assert "--history-root" in text
    assert "--hook" in text
    assert "--non-interactive" in text
    assert "independent tests" in text
    assert "named keep-out" in text
    assert "both ends" in text
    assert "CalculiX" in text
    assert "make_part()" in text
    assert "independent reviewer agent" in text
    assert "CHECK_OPT_OUT" in text


def test_skill_local_setup_publishes_and_snapshots_to_separate_roots(tmp_path, monkeypatch):
    project = tmp_path / "my-part"
    monkeypatch.chdir(tmp_path)
    for command in _materialize_commands(_setup_block()):
        argv = _substitute(command, project)
        if argv[0] == "cd":
            monkeypatch.chdir(project)
            continue
        if argv[0] == "git":
            _git(project, *argv[1:])
            continue
        assert argv[:3] == ["python", "-m", "materialize"]
        assert main(argv[3:]) == 0
    sha = _git(project, "rev-parse", "HEAD").strip()
    pulled = project / "pulled" / "clip" / "model.3mf"
    assert pulled.is_file()
    published = project / "data" / "artifacts" / "parts" / sha / "clip" / "model.3mf"
    assert published.is_file()
    assert pulled.read_bytes() == published.read_bytes()
    snapshot = project / "data" / "history" / "history" / "my-part" / "snapshots" / sha / "manifest.json"
    assert snapshot.is_file()
    restored = project / "pulled" / "snapshot" / "parts" / "clip" / "part.py"
    assert restored.is_file()
    assert restored.read_text(encoding="utf-8") == (project / "parts" / "clip" / "part.py").read_text(encoding="utf-8")
    listed = json.loads((project / "data" / "history" / "cad" / "history" / "my-part" / "index.json").read_text())
    assert any(entry["sha"] == sha for entry in listed["snapshots"])
    assert not (project / "data" / "artifacts" / "snapshots" / sha).exists()


def _setup_block() -> str:
    text = SKILL.read_text(encoding="utf-8")
    marker = "```bash\n"
    start = text.index(marker)
    rest = text[start + len(marker) :]
    return rest[: rest.index("```")]


def _materialize_commands(block: str) -> list[list[str]]:
    lines = []
    pending = ""
    for raw in block.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pending += " " + stripped
        if stripped.endswith("\\"):
            pending = pending[:-1]
            continue
        argv = shlex.split(pending.strip())
        pending = ""
        if _is_shell_helper(argv):
            continue
        lines.append(argv)
    if pending.strip():
        argv = shlex.split(pending.strip())
        if not _is_shell_helper(argv):
            lines.append(argv)
    return lines


def _is_shell_helper(argv: list[str]) -> bool:
    """Skip assignment and git-config lines the runner cannot execute as argv."""
    if not argv:
        return True
    if argv[0].startswith("SHA="):
        return True
    return argv[0] == "git" and len(argv) > 1 and argv[1] == "config"


def _substitute(argv: list[str], project: Path) -> list[str]:
    sha = ""
    if (project / ".git").exists():
        try:
            sha = _git(project, "rev-parse", "HEAD").strip()
        except subprocess.CalledProcessError:
            sha = ""
    out = []
    for arg in argv:
        arg = arg.replace("my-part", str(project) if arg == "my-part" else "my-part")
        if arg == "cd":
            out.append(arg)
            continue
        arg = arg.replace("$SHA", sha)
        out.append(arg)
    # `cd my-part` becomes `cd <path>` because the directory token equals the name.
    if out and out[0] == "cd":
        return ["cd", str(project)]
    if out and out[0] == "git" and out[1] == "add":
        return ["git", "add", "-A"]
    return out


def _git(project: Path, *args: str) -> str:
    if args and args[0] == "commit":
        _git(project, "config", "user.name", "Nathan")
        _git(project, "config", "user.email", "nathan@example.com")
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-11-17T15:04:05-05:00"
    env["GIT_COMMITTER_DATE"] = "2026-11-17T20:04:05Z"
    completed = subprocess.run(
        ["git", "-C", str(project), *args],
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )
    return completed.stdout
