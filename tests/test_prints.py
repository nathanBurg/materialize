"""Local tracker unit tests and CLI round trips."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from materialize import cli, prints
from materialize.errors import CommandError

STATES = ("planned", "sliced", "gated", "held", "printing", "done", "failed", "superseded")
FORWARD = {"planned": "sliced", "sliced": "gated", "gated": "printing"}


@pytest.mark.parametrize("old", STATES)
@pytest.mark.parametrize("new", STATES)
def test_every_transition(old, new):
    plate = {"parts": {"clip": 2}, "state": old, "revision": "B"}
    if old == "held":
        plate.update(reason="wait", held_by="Sam", resume="sliced")
    if old in ("failed", "superseded"):
        plate["reason"] = "old"
    data = {"plates": {"p": plate}}
    before = deepcopy(data)
    valid = (
        (old in FORWARD and new in (FORWARD[old], "held", "superseded"))
        or (old == "held" and new in ("sliced", "superseded"))
        or (old == "printing" and new in ("done", "failed"))
    )
    reason = "test" if new in ("held", "failed", "superseded") else None
    by = "Jo" if new == "held" else None
    if valid:
        prints.transition(data, "p", new, reason, by)
        updated = data["plates"]["p"]
        assert updated["state"] == new
        assert updated["revision"] == "B"
        assert updated["parts"] == {"clip": 2}
        assert updated.get("held_by") == by
        assert updated.get("reason") == reason
    else:
        with pytest.raises(CommandError):
            prints.transition(data, "p", new, reason, by)
        assert data == before


@pytest.mark.parametrize("stage", FORWARD)
def test_hold_only_releases_to_prior_stage(stage):
    data = {"plates": {"p": {"state": stage, "parts": {"clip": 1}}}}
    prints.transition(data, "p", "held", "checking fit", "Jo")
    for other in FORWARD.keys() - {stage}:
        with pytest.raises(CommandError):
            prints.transition(data, "p", other)
    prints.transition(data, "p", stage)
    assert data["plates"]["p"] == {"state": stage, "parts": {"clip": 1}, "revision": None}


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def invoke(*args, error=False, human=False):
        assert cli.main(["prints", *args]) == int(error)
        out = capsys.readouterr().out
        if human:
            return out
        result = json.loads(out)
        assert result["ok"] is not error
        assert result["command"] == "prints"
        return result

    return invoke


def printing(run, name):
    run("plan", name, "clip=2", "pin=1", "--revision", "r3")
    for state in ("sliced", "gated", "printing"):
        run("set", name, state)


def test_inventory_outcomes_left_and_replacements(run):
    run("require", "clip", "2")
    run("require", "pin", "1")
    printing(run, "a")
    run("set", "a", "failed", error=True)
    failed = run("set", "a", "failed", "--reason", "warp")
    assert failed["parts"]["clip"] == {
        "required": 2, "needed": 2, "good": 0, "failed": 2, "superseded": 0,
        "losses": [{"kind": "failed", "plate": "a", "qty": 2, "reason": "warp", "revision": "r3"}],
    }
    run("plan", "b", "pin=1", "--revision", "r2")
    run("set", "b", "superseded", "--reason", "new CAD")
    printing(run, "c")
    done = run("set", "c", "done")
    assert done["parts"]["clip"]["good"] == 2
    assert done["parts"]["pin"]["superseded"] == 1
    assert done["parts"]["pin"]["losses"][-1]["revision"] == "r2"
    run("set", "c", "done", error=True)
    left = run("left", "--json")
    assert left["parts"] == {}
    assert set(left["plates"]) == {"a", "b"}
    run("broken", "clip", "1", "--reason", "crack", "--revision", "r3")
    run("broken", "pin", "1", "--reason", "fit", "--reprint")
    parts = run("left", "--json")["parts"]
    assert parts["clip"]["good"] == 1
    assert parts["clip"]["failed"] == 3
    assert parts["clip"]["needed"] == parts["pin"]["needed"] == 1
    assert parts["clip"]["losses"][-1]["reason"] == "crack"
    assert parts["clip"]["losses"][-1]["revision"] == "r3"
    assert parts["pin"]["superseded"] == 2
    assert parts["pin"]["losses"][-1]["revision"] is None
    run("broken", "pin", "1", "--reason", "again", error=True)
    printing(run, "d")
    run("set", "d", "done")
    assert run("left", "--json")["parts"] == {}
    assert run("status", "--json")["parts"]["clip"]["good"] == 3


def test_manual_is_live_and_hold_visible(run, tmp_path):
    manual = tmp_path / "assemblies/rig/manual/manual.md"
    manual.parent.mkdir(parents=True)
    table = "| Plate | Assembly | Parts |\n| --- | --- | --- |\n| 01 | rig | clip, clip, pin |\n"
    manual.write_text(table)
    assert run("left", "--json")["parts"]["clip"]["required"] == 2
    assert not Path("prints.json").exists()
    manual.write_text(table + "| 02 | leg | clip, foot |\n")
    run("require", "clip", "10", error=True)
    run("plan", "mixed", "foot=1", "pin=1", error=True)
    run("plan", "01", "clip=2", "pin=1")
    run("set", "01", "held", "--by", "Jo", error=True)
    run("set", "01", "held", "--reason", "fit check", error=True)
    run("set", "01", "held", "--reason", "fit check", "--by", "Jo")
    report = run("left", human=True)
    assert "HELD by Jo" in report and "fit check" in report and "2 x clip" in report
    left = run("left", "--json")
    assert left["parts"]["clip"]["needed"] == 3
    assert left["plates"]["01"]["reason"] == "fit check"
    assert left["plates"]["01"]["held_by"] == "Jo"


@pytest.mark.parametrize("args", [
    ["require", "clip", "0"], ["require", "clip", "-1"], ["plan", "x", "clip=0"],
    ["plan", "x", "clip=1", "clip=2"], ["plan", "x", "other=2"], ["plan", "x", "clip"],
    ["plan", "p", "clip=1"], ["set", "missing", "sliced"], ["set", "p", "printing"],
    ["set", "p", "superseded", "--reason", " "], ["broken", "clip", "-2", "--reason", "chip"],
    ["broken", "clip", "1", "--reason", " "],
])
def test_invalid_commands_preserve_file(run, args):
    run("require", "clip", "1")
    run("plan", "p", "clip=1")
    before = Path("prints.json").read_bytes()
    run(*args, error=True)
    assert Path("prints.json").read_bytes() == before


def test_atomic_replace_and_busy_writer(run, monkeypatch):
    run("require", "clip", "1")
    path = Path("prints.json")
    before = path.read_bytes()

    def fail_replace(source, target):
        assert target.read_bytes() == before
        assert source.parent == target.parent
        assert json.loads(source.read_text())["required"] == {"clip": 2}
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert "replace failed" in run("require", "clip", "2", error=True)["error"]
    assert path.read_bytes() == before
    staged = Path("prints.json.tmp")
    assert not staged.exists()
    staged.write_text("busy")
    run("require", "clip", "2", error=True)
    assert staged.read_text() == "busy"
    assert path.read_bytes() == before


def test_missing_or_corrupt_tracker_is_not_empty_work(run):
    run("left", "--json", error=True)
    Path("prints.json").write_text("{")
    run("require", "clip", "2", error=True)
    assert Path("prints.json").read_text() == "{"


def test_subdirectory_uses_project_file_without_trajectory(run, tmp_path, monkeypatch):
    from materialize import trajectory

    monkeypatch.setattr(trajectory, "guard", lambda *_: pytest.fail("local commands must skip uploads"))
    (tmp_path / "materialize.toml").touch()
    nested = tmp_path / "parts/clip"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    run("require", "clip", "1")
    assert (tmp_path / "prints.json").is_file()
    assert not (nested / "prints.json").exists()
    monkeypatch.chdir(tmp_path)
    assert run("left", "--json")["parts"]["clip"]["needed"] == 1
