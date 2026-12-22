"""Project scaffold and the post-commit snapshot hook."""

import json
import os
import subprocess
import sys
from pathlib import Path

from materialize.cli import main


def test_init_writes_layout_and_r2_config_without_secrets(tmp_path, capsys):
    project = tmp_path / "scope"
    assert (
        main(
            [
                "init",
                str(project),
                "--backend",
                "r2",
                "--bucket",
                "widgets",
                "--account-id",
                "acct1",
                "--part",
                "bracket",
                "--assembly",
                "head",
                "--non-interactive",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["part"] == "bracket"
    text = (project / "materialize.toml").read_text(encoding="utf-8")
    assert 'backend = "r2"' in text
    assert "acct1.r2.cloudflarestorage.com" in text
    assert "SECRET" not in text
    assert (project / "parts" / "bracket" / "part.py").is_file()
    assert (project / "assemblies" / "head" / "assembly.py").is_file()
    manual = (project / "assemblies" / "head" / "manual" / "manual.md").read_text(encoding="utf-8")
    assert "Plate" in manual
    assert "bracket" in manual
    agents = (project / "AGENTS.md").read_text(encoding="utf-8")
    assert "Do not put secrets" in agents
    assert "keep-out" in agents
    assert "heat_set_insert" in agents
    assert "materialize check" in agents
    assert "materialize slice jobs/bracket" in agents
    assert "materialize approve jobs/bracket slice" in agents
    assert "materialize print jobs/bracket" in agents
    assert "materialize view jobs" in agents
    assert "Seats, mates, and datums" in agents
    assert "independent reviewer agent" in agents
    assert ".env" in (project / ".gitignore").read_text(encoding="utf-8")
    original = (project / "parts" / "bracket" / "part.py").read_text(encoding="utf-8")
    original_config = (project / "materialize.toml").read_text(encoding="utf-8")
    assert main(["init", str(project), "--backend", "local", "--bucket", "", "--non-interactive"]) == 1
    assert (project / "parts" / "bracket" / "part.py").read_text(encoding="utf-8") == original
    kept = (project / "materialize.toml").read_text(encoding="utf-8")
    assert kept == original_config
    assert 'backend = "r2"' in kept
    assert 'bucket = "widgets"' in kept
    assert main(["init", str(project), "--backend", "local", "--force", "--non-interactive"]) == 0
    forced = (project / "materialize.toml").read_text(encoding="utf-8")
    assert 'backend = "local"' in forced
    assert 'bucket = ""' in forced or "bucket = ''" in forced


def test_hook_snapshots_the_commit(tmp_path, monkeypatch, capsys):
    project = tmp_path / "hw"
    assert (
        main(
            [
                "init",
                str(project),
                "--backend",
                "local",
                "--root",
                "data/store",
                "--hook",
                "--non-interactive",
            ]
        )
        == 0
    )
    capsys.readouterr()
    _git(project, "config", "user.name", "Nathan")
    _git(project, "config", "user.email", "nathan@example.com")
    _git(project, "add", "-A")
    env = os.environ.copy()
    env["MATERIALIZE_PYTHON"] = sys.executable
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env["GIT_AUTHOR_DATE"] = "2026-11-17T15:04:05-05:00"
    env["GIT_COMMITTER_DATE"] = "2026-11-17T20:04:05Z"
    subprocess.run(["git", "-C", str(project), "commit", "-m", "scaffold"], check=True, env=env)
    sha = _git(project, "rev-parse", "HEAD").strip()
    manifest = project / "data" / "store" / "history" / "hw" / "snapshots" / sha / "manifest.json"
    assert manifest.is_file()
    listed = json.loads(manifest.read_text(encoding="utf-8"))
    paths = {row["path"] for row in listed["files"]}
    assert "parts/clip/part.py" in paths
    assert (project / "data" / "store" / "cad" / "history" / "hw" / "index.json").is_file()
    hook = _git(project, "rev-parse", "--absolute-git-dir").strip()
    text = Path(hook, "hooks", "post-commit").read_text(encoding="utf-8")
    assert "materialize-snapshot-hook" in text
    assert "MATERIALIZE_PYTHON" in text
    assert sys.executable not in text
    assert "--if-enabled" in text

    blocked = Path(hook) / "hooks" / "post-commit"
    blocked.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["init", str(project), "--hook", "--non-interactive"]) == 1
    assert "foreign" in blocked.read_text(encoding="utf-8")


def test_hook_is_a_noop_when_history_is_off(tmp_path, monkeypatch):
    project = tmp_path / "hw"
    assert (
        main(
            [
                "init",
                str(project),
                "--backend",
                "local",
                "--root",
                "data/store",
                "--hook",
                "--non-interactive",
            ]
        )
        == 0
    )
    config = project / "materialize.toml"
    config.write_text(config.read_text(encoding="utf-8") + "\n[storage.history]\nenabled = false\n", encoding="utf-8")
    _git(project, "config", "user.name", "Nathan")
    _git(project, "config", "user.email", "nathan@example.com")
    _git(project, "add", "-A")
    env = os.environ.copy()
    env["MATERIALIZE_PYTHON"] = sys.executable
    result = subprocess.run(
        ["git", "-C", str(project), "commit", "-m", "history off"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "history storage is turned off" not in result.stderr
    assert "history_disabled" not in result.stdout
    assert "history_disabled" not in result.stderr
    assert "{" not in result.stdout
    snapshots = project / "data" / "store" / "snapshots"
    assert not snapshots.exists()
    monkeypatch.chdir(project)
    assert main(["snapshot", "--backend", "local"]) == 1


def test_hook_uses_the_checkout_venv(tmp_path):
    project = tmp_path / "hw"
    assert main(["init", str(project), "--backend", "local", "--root", "data/store", "--hook", "--non-interactive"]) == 0
    bindir = project / ".venv" / "bin"
    bindir.mkdir(parents=True)
    # A real project venv is an interpreter at this path. A symlink would make
    # Python look for site-packages next to the link, so this is a small wrapper.
    (bindir / "python").write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
    (bindir / "python").chmod(0o755)
    _git(project, "config", "user.name", "Nathan")
    _git(project, "config", "user.email", "nathan@example.com")
    _git(project, "add", "-A")
    env = os.environ.copy()
    env.pop("MATERIALIZE_PYTHON", None)
    result = subprocess.run(
        ["git", "-C", str(project), "commit", "-m", "venv python"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    sha = _git(project, "rev-parse", "HEAD").strip()
    assert (project / "data" / "store" / "history" / "hw" / "snapshots" / sha / "manifest.json").is_file()


def test_hook_follows_core_hooks_path(tmp_path):
    project = tmp_path / "hw"
    assert main(["init", str(project), "--backend", "local", "--non-interactive"]) == 0
    subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
    custom = project / ".githooks"
    _git(project, "config", "core.hooksPath", ".githooks")
    assert main(["init", str(project), "--hook", "--non-interactive"]) == 0
    hook = custom / "post-commit"
    assert hook.is_file()
    assert "materialize-snapshot-hook" in hook.read_text(encoding="utf-8")
    git_dir = Path(_git(project, "rev-parse", "--absolute-git-dir").strip())
    assert not (git_dir / "hooks" / "post-commit").exists()


def test_snapshot_install_hook_replaces_the_init_hook(tmp_path, monkeypatch):
    project = tmp_path / "hw"
    assert main(["init", str(project), "--backend", "local", "--hook", "--non-interactive"]) == 0
    monkeypatch.chdir(project)
    assert main(["snapshot", "install-hook", "--repo", str(project), "--backend", "local"]) == 0
    hook = Path(_git(project, "rev-parse", "--absolute-git-dir").strip()) / "hooks" / "post-commit"
    text = hook.read_text(encoding="utf-8")
    assert "materialize-snapshot-hook" in text
    assert "--config" in text


def test_plain_init_keeps_an_r2_backend(tmp_path, capsys):
    project = tmp_path / "scope"
    assert (
        main(
            [
                "init",
                str(project),
                "--backend",
                "r2",
                "--bucket",
                "widgets",
                "--account-id",
                "acct1",
                "--non-interactive",
            ]
        )
        == 0
    )
    capsys.readouterr()
    original = (project / "materialize.toml").read_text(encoding="utf-8")
    assert main(["init", str(project), "--non-interactive"]) == 0
    assert (project / "materialize.toml").read_text(encoding="utf-8") == original
    fresh = tmp_path / "fresh"
    assert main(["init", str(fresh), "--non-interactive"]) == 0
    assert 'backend = "local"' in (fresh / "materialize.toml").read_text(encoding="utf-8")


def test_init_hook_keeps_a_mapped_snapshot_hook(tmp_path, monkeypatch):
    project = tmp_path / "hw"
    assert main(["init", str(project), "--backend", "local", "--hook", "--non-interactive"]) == 0
    monkeypatch.chdir(project)
    export = tmp_path / "export"
    assert (
        main(
            [
                "snapshot",
                "install-hook",
                "--repo",
                str(project),
                "--map",
                "assembly=cad/v0/assembly",
                "--backend",
                "local",
                "--export-dir",
                str(export),
            ]
        )
        == 0
    )
    hook = Path(_git(project, "rev-parse", "--absolute-git-dir").strip()) / "hooks" / "post-commit"
    mapped = hook.read_text(encoding="utf-8")
    assert "--config" in mapped
    assert main(["init", str(project), "--hook", "--non-interactive"]) == 0
    assert hook.read_text(encoding="utf-8") == mapped
    config = json.loads((Path(_git(project, "rev-parse", "--absolute-git-dir").strip()) / "materialize-snapshot.json").read_text())
    assert config["tracks"]["assembly"] == "cad/v0/assembly"


def test_legacy_snapshots_prefix_conflicts_with_the_flag(tmp_path):
    project = tmp_path / "lg"
    project.mkdir()
    (project / "materialize.toml").write_text(
        "\n".join(
            [
                "[storage]",
                'backend = "local"',
                'snapshots_prefix = "legacy"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert main(["init", str(project), "--snapshots-prefix", "other", "--non-interactive"]) == 1
    text = (project / "materialize.toml").read_text(encoding="utf-8")
    assert 'snapshots_prefix = "legacy"' in text
    assert "other" not in text
    assert main(["init", str(project), "--snapshots-prefix", "legacy", "--non-interactive"]) == 0
    from materialize.config import load_storage_settings

    assert load_storage_settings(project).prefixes["snapshots"] == "legacy"


def test_snapshots_prefix_conflicts_with_the_saved_value(tmp_path):
    project = tmp_path / "scope"
    assert main(["init", str(project), "--snapshots-prefix", "cad/snaps", "--non-interactive"]) == 0
    assert main(["init", str(project), "--snapshots-prefix", "other", "--non-interactive"]) == 1
    text = (project / "materialize.toml").read_text(encoding="utf-8")
    assert "cad/snaps" in text
    assert "other" not in text


def test_init_appends_missing_gitignore_entries(tmp_path):
    project = tmp_path / "scope"
    project.mkdir()
    (project / ".gitignore").write_text("notes.txt\n", encoding="utf-8")
    assert main(["init", str(project), "--non-interactive"]) == 0
    lines = (project / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "notes.txt"
    assert ".env" in lines
    assert "data/" in lines


def test_repo_agents_doc_lists_both_modes():
    text = Path("AGENTS.md").read_text(encoding="utf-8")
    assert "publish" in text
    assert "snapshot" in text
    assert "pull" in text
    assert "doctor" in text
    assert "dirty" in text
    assert "keep-out" in text
    assert "heat_set_insert" in text
    assert "materialize check" in text
    assert "Seats, mates, and datums" in text
    assert "independent reviewer agent" in text


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)
