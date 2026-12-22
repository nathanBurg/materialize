"""Part and slice IDs: format, check character, registry, CLI, and the QA gate."""

import json
import os
import random
import re
import subprocess
import threading
from pathlib import Path

import pytest

from materialize import partid
from materialize.cli import main
from materialize.errors import CommandError
from materialize.idregistry import Registry, slice_settings_hash
from materialize.qa.run import check_path
from materialize.storage import LocalStore
from tests.test_pipeline import PROFILES, write_fake_orca

COMMIT = "a" * 40
SETTINGS = "b" * 64


def _commits(count):
    return [f"{index:040x}" for index in range(count)]


def test_alphabet_has_thirty_unambiguous_glyphs():
    assert len(partid.ALPHABET) == 30 == len(set(partid.ALPHABET))
    assert not set("01ILOU") & set(partid.ALPHABET)
    rng = random.Random(7)
    for _ in range(500):
        pid = partid.make_id("AB", "A", f"{rng.getrandbits(160):040x}", f"{rng.getrandbits(256):064x}")
        assert set(str(pid).replace("-", "")) <= set(partid.ALPHABET)


def test_format_example_and_round_trip():
    pid = partid.make_id("AB", "A", COMMIT, SETTINGS)
    text = str(pid)
    assert len(text) == len("AB-A-") + partid.SLICE_LENGTH + 1
    parsed = partid.parse_id(text)
    assert (parsed.code, parsed.rev, parsed.slice, parsed.check) == ("AB", "A", text[5:10], text[10])
    assert parsed == pid
    assert partid.parse_id(text.lower()) == pid


def test_same_inputs_give_the_same_id_and_four_iterations_differ():
    first = partid.make_id("AB", "A", COMMIT, SETTINGS)
    assert partid.make_id("AB", "A", COMMIT, SETTINGS) == first
    four = [partid.make_id("AB", "A", commit, SETTINGS) for commit in _commits(4)]
    assert len({pid.slice for pid in four}) == 4
    assert {(pid.code, pid.rev) for pid in four} == {("AB", "A")}
    other_settings = partid.make_id("AB", "A", COMMIT, "c" * 64)
    assert other_settings.slice != first.slice
    assert partid.make_id("AB", "B", COMMIT, SETTINGS).slice == first.slice


def test_longer_slice_starts_with_the_shorter_one():
    short = partid.slice_suffix(COMMIT, SETTINGS)
    assert partid.slice_suffix(COMMIT, SETTINGS, 6).startswith(short)
    assert len(partid.parse_id(str(partid.make_id("AB", "A", COMMIT, SETTINGS, 7))).slice) == 7


def _glyph_ids():
    """IDs of every legal shape: codes of 2 to 4, slices of 5 to 12."""
    for index, commit in enumerate(_commits(120)):
        code = ("AB", "ABC", "ABCD")[index % 3]
        yield partid.make_id(code, "K", commit, SETTINGS, partid.SLICE_LENGTH + index % 8)


def _regroup(glyphs, code_length):
    return f"{glyphs[:code_length]}-{glyphs[code_length]}-{glyphs[code_length + 1:]}"


def test_check_character_algebra_catches_every_substitution_and_neighbour_swap():
    # Exhaustive over all glyph pairs at every position the longest ID can use, the
    # check position included. No allowance for misses.
    powers = partid._POWERS
    mul = partid._multiply
    assert sorted(partid.SIGMA) == list(range(30))
    for i in range(len(powers) - 1):
        for x in range(30):
            for y in range(30):
                if x == y:
                    continue
                assert powers[i][x] != powers[i][y]
                left, right = powers[i + 1], powers[i]
                assert mul(right[x], left[y]) != mul(right[y], left[x])


def test_check_character_catches_every_substitution_and_neighbour_swap_in_real_ids():
    checked = 0
    for pid in _glyph_ids():
        text = str(pid)
        glyphs = text.replace("-", "")
        n = len(pid.code)
        for index, char in enumerate(glyphs):
            for other in partid.ALPHABET:
                if other != char:
                    with pytest.raises(partid.PartIdError):
                        partid.parse_id(_regroup(glyphs[:index] + other + glyphs[index + 1:], n))
                    checked += 1
        for index in range(len(glyphs) - 1):
            if glyphs[index] != glyphs[index + 1]:
                swapped = glyphs[:index] + glyphs[index + 1] + glyphs[index] + glyphs[index + 2:]
                with pytest.raises(partid.PartIdError):
                    partid.parse_id(_regroup(swapped, n))
                checked += 1
    assert checked > 40000


def test_missing_or_extra_character_fails():
    # A lost glyph in a standard ID always breaks the form. An extra glyph in the
    # one-character REV does too. An extra glyph in the code or slice can still be a
    # legal longer ID, and about 3.4% of those insertions still parse.
    for commit in _commits(40):
        text = str(partid.make_id("AB", "K", commit, SETTINGS))
        assert text[2] == "-" and text[4] == "-" and len(text) == 11
        for index in range(len(text)):
            if text[index] != "-":
                with pytest.raises(partid.PartIdError):
                    partid.parse_id(text[:index] + text[index + 1:])
        with pytest.raises(partid.PartIdError):
            partid.parse_id(text[:3] + "2" + text[3:])
    accepted = total = 0
    for commit in _commits(80):
        text = str(partid.make_id("AB", "K", commit, SETTINGS))
        for index in [0, 1, 2, *range(5, 11)]:
            for glyph in partid.ALPHABET:
                total += 1
                try:
                    partid.parse_id(text[:index] + glyph + text[index:])
                except partid.PartIdError:
                    continue
                accepted += 1
    assert 0 < accepted / total < 0.08
    missed = total = 0
    for commit in _commits(40):
        text = str(partid.make_id("ABC", "K", commit, SETTINGS, 6))
        for index in range(len(text)):
            if text[index] == "-":
                continue
            total += 1
            try:
                partid.parse_id(text[:index] + text[index + 1:])
            except partid.PartIdError:
                continue
            missed += 1
    assert missed / total < 0.08


def test_documented_examples_are_valid():
    for example in ("AB-A-7K3QMZ",):
        assert str(partid.parse_id(example)) == example
    docs = (Path(__file__).resolve().parents[1] / "docs" / "part-ids.md").read_text()
    for found in set(re.findall(r"\b[2-9A-Z]{2,4}-[2-9A-Z]-[2-9A-Z]{6,13}\b", docs)):
        partid.parse_id(found)


@pytest.mark.parametrize("text", ["", "AB", "AB-A", "A-A-7K3QMZ", "ABCDE-A-7K3QMZ", "AB-AA-7K3QMZ",
                                  "AB-A-7K3Q", "AB-A-7K0QMZ", "AB-A-7K3QMZ-2", "AB-O-7K3QMZ"])
def test_malformed_ids_are_rejected(text):
    with pytest.raises(partid.PartIdError):
        partid.parse_id(text)


def test_suggested_codes_come_from_the_name():
    assert list(partid.suggest_codes("actuator_block")) == ["AB", "AC", "ACT", "ACTA"]
    assert next(partid.suggest_codes("stage_clip")) == "SC"
    assert list(partid.suggest_codes("cube")) == ["CB", "CBE"]


def test_assign_is_stable_and_never_reuses_a_code(tmp_path):
    registry = Registry(LocalStore(tmp_path / "store"))
    assert registry.assign("actuator_block") == "AB"
    assert registry.assign("actuator_block") == "AB"
    assert registry.assign("alpha_beam") == "AP"
    with pytest.raises(CommandError, match="belongs to actuator_block"):
        registry.assign("another", "AB")
    with pytest.raises(CommandError, match="already has code AB"):
        registry.assign("actuator_block", "ZZ")
    assert registry.assign("stage_clip", "sc") == "SC"
    assert registry.part_for("SC") == "stage_clip"
    with pytest.raises(CommandError, match="2 to 4"):
        registry.assign("bad", "A")
    with pytest.raises(CommandError, match="2 to 4"):
        registry.assign("bad", "AO")


def test_assign_without_a_free_code_asks_for_one(tmp_path):
    registry = Registry(LocalStore(tmp_path / "store"))
    registry.assign("owner", "TP")
    with pytest.raises(CommandError, match="no free code"):
        registry.assign("t_p")


def _issue(registry, part="actuator_block", rev="A", commit=COMMIT, settings=SETTINGS):
    return registry.issue(part, rev, f"{part}/part.py", commit, settings, {"job.gcode.3mf": "f" * 64})


def test_issue_needs_a_code_and_is_stable(tmp_path):
    registry = Registry(LocalStore(tmp_path / "store"))
    with pytest.raises(CommandError, match="id assign"):
        _issue(registry)
    registry.assign("actuator_block")
    record, created = _issue(registry)
    again, created_again = _issue(registry)
    assert created and not created_again
    assert again == record
    assert record["id"] == str(partid.make_id("AB", "A", COMMIT, SETTINGS))
    for name in ("part", "rev", "cad_file", "cad_commit", "settings_hash", "artifacts"):
        assert name in record
    with pytest.raises(CommandError, match="revision"):
        _issue(registry, rev="O")


def test_four_iterations_get_four_ids_and_resolve_back(tmp_path):
    registry = Registry(LocalStore(tmp_path / "store"))
    registry.assign("actuator_block")
    records = [_issue(registry, commit=commit)[0] for commit in _commits(4)]
    ids = [record["id"] for record in records]
    assert len(set(ids)) == 4
    assert {text[:5] for text in ids} == {"AB-A-"}
    for record in records:
        found = registry.get(record["id"])
        assert (found["cad_commit"], found["settings_hash"]) == (record["cad_commit"], record["settings_hash"])
    assert sorted(row["id"] for row in registry.list("actuator_block")) == sorted(ids)
    assert registry.list("nothing") == []


def test_a_suffix_collision_extends_the_slice_and_never_overwrites(tmp_path, monkeypatch):
    real = partid.slice_suffix
    # Force the first five characters to collide for two different commits.
    monkeypatch.setattr(partid, "slice_suffix", lambda commit, settings, length=5: "22222" + real(commit, settings, length)[5:])
    registry = Registry(LocalStore(tmp_path / "store"))
    registry.assign("actuator_block")
    first, _ = _issue(registry, commit="1" * 40)
    second, created = _issue(registry, commit="2" * 40)
    assert created
    assert len(first["id"]) + 1 == len(second["id"])
    assert second["id"] != first["id"]
    assert _issue(registry, commit="1" * 40)[0] == first
    assert _issue(registry, commit="2" * 40)[0] == second
    assert registry.get(first["id"])["cad_commit"] == "1" * 40
    assert registry.get(second["id"])["cad_commit"] == "2" * 40
    assert partid.parse_id(second["id"]).code == "AB"


def test_registry_records_are_written_once(tmp_path):
    store = LocalStore(tmp_path / "store")
    registry = Registry(store)
    registry.assign("actuator_block")
    record, _ = _issue(registry)
    key = f"ids/issued/{record['id']}.json"
    before = store.read(key)
    with pytest.raises(FileExistsError):
        store.put_if_absent(key, b"changed")
    _issue(registry)
    assert store.read(key) == before


def test_settings_hash_ignores_estimates_and_follows_profiles():
    base = {"printer": "x1c", "profiles": {"machine": {"name": "m", "sha256": "1"}}, "bed_type": "Textured PEI Plate",
            "orca": "2.4.2", "process_overrides": {}, "bosses": []}
    same = {**base, "estimated_seconds": 5, "warnings": ["x"]}
    assert slice_settings_hash(base) == slice_settings_hash(same)
    assert slice_settings_hash(base) != slice_settings_hash({**base, "process_overrides": {"sparse_infill_density": "20%"}})
    assert slice_settings_hash(base) != slice_settings_hash({**base, "profiles": {"machine": {"name": "m", "sha256": "2"}}})


GATE_MODULE = '''PART_NAME = "gate"
CHECK_OPT_OUT = {{"print": "no mesh in this test"}}
{lines}
'''


def _gate(tmp_path, lines):
    path = tmp_path / f"gate{len(list(tmp_path.glob('gate*.py')))}.py"
    path.write_text(GATE_MODULE.format(lines=lines))
    return check_path(path)


def _messages(result):
    return [item["message"] for item in result["findings"] if item["check"] == "part_id"]


@pytest.fixture
def local_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("MATERIALIZE_STORAGE", "local")
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.chdir(tmp_path)
    return Registry(LocalStore(tmp_path / "store"))


def test_gate_ignores_parts_that_declare_nothing(tmp_path):
    assert _messages(_gate(tmp_path, "")) == []


def test_gate_passes_a_registered_id_and_rejects_the_rest(tmp_path, local_registry):
    local_registry.assign("gate", "GT")
    record, _ = _issue(local_registry, part="gate")
    good = record["id"]
    ok = _gate(tmp_path, f'PART_CODE = "GT"\nPART_REV = "A"\nPART_ID = "{good}"')
    assert ok["ok"] and _messages(ok) == []

    bad_check = good[:-1] + ("2" if good[-1] != "2" else "3")
    result = _gate(tmp_path, f'PART_ID = "{bad_check}"')
    assert not result["ok"] and "check character" in _messages(result)[0]

    unknown = str(partid.make_id("GT", "A", "9" * 40, SETTINGS))
    assert "not in the registry" in _messages(_gate(tmp_path, f'PART_ID = "{unknown}"'))[0]

    assert "PART_REV B" in _messages(_gate(tmp_path, f'PART_REV = "B"\nPART_ID = "{good}"'))[0]
    assert "PART_CODE" in _messages(_gate(tmp_path, f'PART_CODE = "ZZ"\nPART_ID = "{good}"'))[0]
    assert "invalid" in _messages(_gate(tmp_path, 'PART_CODE = "A"'))[0]
    local_registry.assign("other", "PT")
    foreign = _issue(local_registry, part="other")[0]["id"]
    assert "registered to other" in _messages(_gate(tmp_path, f'PART_ID = "{foreign}"'))[0]


def test_gate_validates_marking_alone_and_rejects_an_empty_id(tmp_path, local_registry):
    assert "MARKING" in _messages(_gate(tmp_path, 'MARKING = {"text_height_mm": 0, "depth_mm": 1}'))[0]
    assert _messages(_gate(tmp_path, 'MARKING = {"text_height_mm": 4, "depth_mm": 0.4}')) == []
    assert "invalid" in _messages(_gate(tmp_path, 'PART_ID = ""'))[0]
    assert "invalid" in _messages(_gate(tmp_path, 'PART_CODE = ""'))[0]
    assert "invalid" in _messages(_gate(tmp_path, 'PART_REV = ""'))[0]


@pytest.mark.parametrize("value", ["float('nan')", "float('inf')", "True", '"4"', "-1"])
def test_marking_rejects_bad_numbers(tmp_path, local_registry, value):
    lines = f'MARKING = {{"text_height_mm": {value}, "depth_mm": 0.4}}'
    assert "MARKING" in _messages(_gate(tmp_path, lines))[0]


def test_marking_names_the_required_keys(tmp_path, local_registry):
    assert "text_height_mm and depth_mm" in _messages(_gate(tmp_path, 'MARKING = {"style": "emboss"}'))[0]

    huge = "1" + "0" * 400
    assert "MARKING" in _messages(_gate(tmp_path, f'MARKING = {{"text_height_mm": {huge}, "depth_mm": 0.4}}'))[0]


def test_gate_fails_closed_without_a_registry(tmp_path):
    pid = partid.make_id("GT", "A", COMMIT, SETTINGS)
    assert "no artifact store" in _messages(_gate(tmp_path, f'PART_ID = "{pid}"'))[0]


def test_gate_validates_the_marking_hook(tmp_path, local_registry):
    local_registry.assign("gate", "GT")
    assert _messages(_gate(tmp_path, 'PART_CODE = "GT"\nMARKING = {"text_height_mm": 4, "depth_mm": 0.4}')) == []
    assert "MARKING" in _messages(_gate(tmp_path, 'PART_CODE = "GT"\nMARKING = {"text_height_mm": 0, "depth_mm": 0.4}'))[0]
    assert "MARKING" in _messages(_gate(tmp_path, 'PART_CODE = "GT"\nMARKING = {"text_height_mm": 4, "depth_mm": 1, "code": "x"}'))[0]


CUBE = '''from build123d import Box

PART_NAME = "idcube"
PART_CODE = "CB"
PART_REV = "A"
{extra}

def make_part(size=20):
    return Box(size, 20, 10)
'''


def _git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()


def _run(capsys, *argv):
    capsys.readouterr()
    code = main(list(argv))
    lines = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(lines[-1])


def test_issue_declare_and_slice_through_the_cli(tmp_path, monkeypatch, capsys, local_registry):
    orca = tmp_path / "orca"
    write_fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    part = repo / "part.py"
    part.write_text(CUBE.format(extra=""))
    (repo / ".gitignore").write_text("__pycache__/\n")
    _git(repo, "add", "part.py", ".gitignore")
    _git(repo, "commit", "-q", "-m", "cube")
    monkeypatch.chdir(repo)
    job = tmp_path / "job"

    assert _run(capsys, "build", str(part), "--out", str(job))[0] == 0
    assert _run(capsys, "approve", str(job), "design")[0] == 0
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "slice a part job" in out["error"]
    assert _run(capsys, "slice", str(job))[0] == 0

    code, issued = _run(capsys, "id", "issue", str(job))
    assert code == 0 and issued["created"] is True
    pid = issued["id"]
    assert pid.startswith("CB-A-")
    commit = _git(repo, "rev-parse", "HEAD")
    assert issued["record"]["cad_commit"] == commit
    assert issued["record"]["cad_file"] == "part.py"
    assert issued["record"]["settings_hash"] == slice_settings_hash(json.loads((job / "job.json").read_text())["slice"])
    assert json.loads((job / "job.json").read_text())["part_id"] == pid
    code, again = _run(capsys, "id", "issue", str(job))
    assert code == 0 and again["id"] == pid and again["created"] is False

    code, resolved = _run(capsys, "id", "resolve", pid.lower())
    assert code == 0 and resolved["record"]["cad_commit"] == commit
    code, bad = _run(capsys, "id", "resolve", pid[:-1] + ("2" if pid[-1] != "2" else "3"))
    assert code == 1 and "check character" in bad["error"]
    code, listed = _run(capsys, "id", "ls", "--part", "idcube")
    assert [row["id"] for row in listed["ids"]] == [pid]
    assert _run(capsys, "id", "assign", "idcube")[1]["code"] == "CB"

    assert _run(capsys, "approve", str(job), "slice")[0] == 0
    code, published = _run(capsys, "publish", str(job))
    assert code == 0
    slice_meta = json.loads((tmp_path / "store" / published["slice_prefix"] / "meta.json").read_text())
    assert slice_meta["part_id"] == pid
    (repo / "scratch.txt").write_text("x")
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "dirty" in out["error"]
    (repo / "scratch.txt").unlink()
    part.write_text(CUBE.format(extra=f'PART_ID = "{pid}"'))
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "changed since the build" in out["error"]
    _git(repo, "commit", "-q", "-am", "declare the ID")
    assert _run(capsys, "build", str(part), "--out", str(job))[0] == 0
    assert "part_id" not in json.loads((job / "job.json").read_text())
    assert _run(capsys, "approve", str(job), "design")[0] == 0
    assert _run(capsys, "slice", str(job))[0] == 0
    assert "part_id" not in json.loads((job / "job.json").read_text())

    monkeypatch.setenv("MATERIALIZE_PRINTER", "a1")
    code, out = _run(capsys, "slice", str(job))
    assert code == 1 and "different model or slice settings" in out["error"]
    failed = json.loads((job / "job.json").read_text())
    assert failed["slice"] is None and "part_id" not in failed
    assert (tmp_path / "store" / "ids" / "issued" / f"{pid}.json").is_file()


def _sliced_cube(tmp_path, monkeypatch, capsys, size=20):
    orca = tmp_path / "orca"
    write_fake_orca(orca)
    monkeypatch.setenv("ORCA_SLICER", str(orca))
    monkeypatch.setenv("MATERIALIZE_SKIP_ORCA_PREFLIGHT", "1")
    monkeypatch.setenv("MATERIALIZE_PROFILES", str(PROFILES))
    monkeypatch.setenv("MATERIALIZE_PRINTER", "x1c")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "part.py").write_text(CUBE.format(extra=""))
    (repo / ".gitignore").write_text("__pycache__/\n")
    _git(repo, "add", "part.py", ".gitignore")
    _git(repo, "commit", "-q", "-m", "cube")
    monkeypatch.chdir(repo)
    return repo


def _slice(capsys, repo, job, size):
    assert _run(capsys, "build", str(repo / "part.py"), "--out", str(job), "--set", f"size={size}")[0] == 0
    assert _run(capsys, "approve", str(job), "design")[0] == 0
    assert _run(capsys, "slice", str(job))[0] == 0


def test_different_geometry_at_one_commit_gets_a_different_id(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    small, large = tmp_path / "small", tmp_path / "large"
    _slice(capsys, repo, small, 20)
    first = _run(capsys, "id", "issue", str(small))[1]
    _slice(capsys, repo, large, 40)
    second = _run(capsys, "id", "issue", str(large))[1]
    assert first["id"] != second["id"]
    assert first["record"]["artifacts"]["model.3mf"] != second["record"]["artifacts"]["model.3mf"]
    # The same inputs rebuilt in another directory give the same ID.
    again = tmp_path / "again"
    _slice(capsys, repo, again, 20)
    repeat = _run(capsys, "id", "issue", str(again))[1]
    assert repeat["id"] == first["id"] and repeat["created"] is False
    assert _run(capsys, "id", "resolve", first["id"])[1]["record"]["artifacts"] == first["record"]["artifacts"]


def test_issue_binds_to_the_jobs_repo_not_the_current_directory(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    job = tmp_path / "job"
    _slice(capsys, repo, job, 20)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _git(elsewhere, "init", "-q")
    (elsewhere / "x").write_text("x")
    _git(elsewhere, "add", "x")
    _git(elsewhere, "commit", "-q", "-m", "other")
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("MATERIALIZE_STORAGE_ROOT", str(tmp_path / "store"))
    code, issued = _run(capsys, "id", "issue", str(job))
    assert code == 0
    assert issued["record"]["cad_commit"] == _git(repo, "rev-parse", "HEAD")
    assert issued["record"]["cad_commit"] != _git(elsewhere, "rev-parse", "HEAD")
    assert issued["record"]["cad_file"] == "part.py"


def test_issue_refuses_a_model_that_changed_since_the_slice(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    job = tmp_path / "job"
    _slice(capsys, repo, job, 20)
    (job / "model.3mf").write_bytes(b"changed")
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "changed since the slice" in out["error"]



def test_issue_refuses_when_the_module_changed_after_the_build(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    job = tmp_path / "job"
    _slice(capsys, repo, job, 20)
    commit_a = _git(repo, "rev-parse", "HEAD")
    built = json.loads((job / "job.json").read_text())
    assert built["build_commit"] == commit_a
    code, issued = _run(capsys, "id", "issue", str(job))
    assert code == 0 and issued["record"]["cad_commit"] == commit_a
    (repo / "part.py").write_text(CUBE.format(extra="").replace("Box(size, 20, 10)", "Box(size, 20, 16)"))
    _git(repo, "commit", "-q", "-am", "geometry")
    commit_b = _git(repo, "rev-parse", "HEAD")
    assert commit_a != commit_b
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "changed since the build" in out["error"]
    assert json.loads((job / "job.json").read_text())["part_id"] == issued["id"]
    assert _run(capsys, "id", "resolve", issued["id"])[1]["record"]["cad_commit"] == commit_a
    later = tmp_path / "later"
    _slice(capsys, repo, later, 20)
    code, fresh = _run(capsys, "id", "issue", str(later))
    assert code == 0 and fresh["record"]["cad_commit"] == commit_b
    assert fresh["id"] != issued["id"]



def test_issue_refuses_a_job_built_while_the_module_was_dirty(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    (repo / "part.py").write_text(CUBE.format(extra="").replace("Box(size, 20, 10)", "Box(size, 20, 16)"))
    job = tmp_path / "job"
    _slice(capsys, repo, job, 20)
    built = json.loads((job / "job.json").read_text())
    assert "build_commit" not in built
    assert built["module_sha256"]
    _git(repo, "commit", "-q", "-am", "the dirty bytes")
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "rebuild it from a clean commit" in out["error"]
    code, out = _run(capsys, "id", "issue", str(job), "--allow-dirty")
    assert code == 1 and "rebuild it from a clean commit" in out["error"]


def test_issue_names_a_missing_module_hash(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    job = tmp_path / "job"
    _slice(capsys, repo, job, 20)
    record = json.loads((job / "job.json").read_text())
    record.pop("module_sha256")
    (job / "job.json").write_text(json.dumps(record, indent=2) + "\n")
    code, out = _run(capsys, "id", "issue", str(job))
    assert code == 1 and "no module hash" in out["error"] and "rebuild it from a clean commit" in out["error"]


def test_slice_gate_binds_the_declared_id_to_the_model_and_settings(tmp_path, local_registry):
    from materialize.qa.ids import check_slice

    local_registry.assign("gate", "GT")
    record, _ = local_registry.issue("gate", "A", "part.py", "1" * 40, SETTINGS, {})

    class Module:
        PART_ID = record["id"]

    assert check_slice(Module, "gate", SETTINGS) == []
    assert "different model or slice settings" in check_slice(Module, "gate", "c" * 64)[0]
    Module.PART_ID = None
    assert check_slice(Module, "gate", "c" * 64) == []


def test_a_failed_slice_clears_the_previous_slice_and_id(tmp_path, monkeypatch, capsys, local_registry):
    repo = _sliced_cube(tmp_path, monkeypatch, capsys)
    job = tmp_path / "job"
    _slice(capsys, repo, job, 20)
    assert _run(capsys, "id", "issue", str(job))[0] == 0
    assert json.loads((job / "job.json").read_text())["part_id"]
    monkeypatch.setenv("ORCA_SLICER", str(tmp_path / "missing-orca"))
    assert _run(capsys, "slice", str(job))[0] == 1
    cleared = json.loads((job / "job.json").read_text())
    assert cleared["slice"] is None and "part_id" not in cleared


def test_part_names_are_validated(tmp_path):
    registry = Registry(LocalStore(tmp_path / "store"))
    for name in ("", ".", "..", "a/", "a/b", "a\nb", "a\x00b", "x" * 101, "-lead", "a b"):
        with pytest.raises(CommandError, match="part name"):
            registry.assign(name, "AB")
    with pytest.raises(CommandError, match="2 to 4"):
        registry.assign("fine", "AB\n")
    assert registry.assign("stage_clip-2.v1", "AB") == "AB"


def test_orphan_reservation_is_released_when_another_writer_names_the_part(tmp_path):
    store = LocalStore(tmp_path / "store")
    registry = Registry(store)
    # Another writer already gave the part code YY. This writer reserves XX first, then loses.
    store.put_if_absent("ids/names/same_part.json", b'{"code": "YY", "part": "same_part"}\n')
    original = registry._read
    calls = []

    def read(key):
        calls.append(key)
        if key == "ids/names/same_part.json" and len(calls) == 1:
            return None  # this writer raced ahead of the other claim
        return original(key)

    registry._read = read
    with pytest.raises(CommandError, match="assigned code YY"):
        registry.assign("same_part", "XX")
    registry._read = original
    assert store.read("ids/parts/XX.json") is None
    assert registry.assign("same_part") == "YY"
    assert registry.part_for("XX") is None


def test_part_for_ignores_a_reservation_no_part_claimed(tmp_path):
    store = LocalStore(tmp_path / "store")
    registry = Registry(store)
    store.put_if_absent("ids/parts/QQ.json", b'{"code": "QQ", "part": "ghost"}\n')
    assert registry.part_for("QQ") is None
    assert registry.assign("ghost", "QQ") == "QQ"
    assert registry.part_for("QQ") == "ghost"


def test_racing_assigns_give_one_code(tmp_path):
    store = LocalStore(tmp_path / "store")
    codes, errors = [], []

    def work():
        try:
            codes.append(Registry(store).assign("wide_door"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(16)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert not errors and len(set(codes)) == 1


def test_local_put_if_absent_is_all_or_nothing(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    payload = b"x" * 2_000_000
    key = "ids/issued/big.json"
    wins, losses, partial = [], [], []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            data = store.read(key)
            if data is not None and data != payload:
                partial.append(len(data))

    def writer():
        try:
            store.put_if_absent(key, payload)
            wins.append(1)
        except FileExistsError:
            losses.append(1)

    watchers = [threading.Thread(target=reader) for _ in range(4)]
    [thread.start() for thread in watchers]
    writers = [threading.Thread(target=writer) for _ in range(32)]
    [thread.start() for thread in writers]
    [thread.join() for thread in writers]
    stop.set()
    [thread.join() for thread in watchers]
    assert len(wins) == 1 and len(losses) == 31 and not partial
    assert store.read(key) == payload
    assert [path.name for path in (tmp_path / "store" / "ids" / "issued").iterdir()] == ["big.json"]


def test_a_failed_write_leaves_no_record_and_the_key_stays_usable(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "store")
    key = "ids/issued/crash.json"
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.put_if_absent(key, b"{}")
    monkeypatch.setattr(os, "fsync", real)
    assert store.read(key) is None
    assert [path.name for path in (tmp_path / "store" / "ids" / "issued").iterdir()] == []
    store.put_if_absent(key, b"{}")
    assert store.read(key) == b"{}"


def test_racing_issues_create_one_record_and_never_crash(tmp_path):
    store = LocalStore(tmp_path / "store")
    Registry(store).assign("actuator_block")
    results, errors = [], []

    def work():
        try:
            results.append(_issue(Registry(store))[0]["id"])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    for round_ in range(10):
        results.clear()
        commit = f"{round_:040x}"
        threads = [threading.Thread(target=lambda: results.append(
            Registry(store).issue("actuator_block", "A", "p.py", commit, SETTINGS, {})[0]["id"])) for _ in range(24)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        assert len(results) == 24 and len(set(results)) == 1
    assert not errors


def test_a_half_written_record_is_waited_for_and_then_reported(tmp_path, monkeypatch):
    from materialize import idregistry

    monkeypatch.setattr(idregistry.time, "sleep", lambda seconds: None)
    store = LocalStore(tmp_path / "store")
    registry = Registry(store)
    registry.assign("actuator_block")
    record, _ = _issue(registry)
    path = tmp_path / "store" / "ids" / "issued" / f"{record['id']}.json"
    good = path.read_bytes()
    path.write_bytes(b"")
    with pytest.raises(CommandError, match="unreadable"):
        registry.get(record["id"])
    attempts = []
    real = store.read

    def read(key):
        attempts.append(key)
        if len(attempts) == 3:
            path.write_bytes(good)
        return real(key)

    store.read = read
    assert registry.get(record["id"])["id"] == record["id"]
    assert len(attempts) == 3


class FakeS3:
    """The few calls S3Store.put_if_absent makes, with switches for backend behaviour."""

    def __init__(self, ignore_header=False, drop_writes=False, conflicts=0):
        self.objects, self.ignore_header, self.drop_writes, self.conflicts = {}, ignore_header, drop_writes, conflicts
        self.puts = 0
        self.deleted = []

    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError

        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
        import io

        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **kwargs):
        from botocore.exceptions import ClientError

        self.puts += 1
        if self.conflicts:
            self.conflicts -= 1
            raise ClientError({"Error": {"Code": "ConditionalRequestConflict"}}, "PutObject")
        if Key in self.objects and not self.ignore_header and kwargs.get("IfNoneMatch") == "*":
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        if not self.drop_writes:
            self.objects[Key] = Body

    def delete_object(self, Bucket, Key, **kwargs):
        self.objects.pop(Key, None)
        self.deleted.append(Key)


@pytest.fixture
def no_sleep(monkeypatch):
    from materialize import storage

    monkeypatch.setattr(storage.time, "sleep", lambda seconds: None)


def test_put_if_absent_names_a_missing_hard_link(tmp_path, monkeypatch):
    import errno

    store = LocalStore(tmp_path / "store")

    def fail(_src, _dst):
        raise OSError(errno.ENOTSUP, "operation not supported")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(CommandError, match="os.link"):
        store.put_if_absent("ids/issued/x.json", b"{}")
    assert store.read("ids/issued/x.json") is None
    assert list((tmp_path / "store" / "ids" / "issued").iterdir()) == []


def test_first_issue_probes_conditional_put_on_s3(no_sleep):
    from materialize.storage import S3Store, ensure_conditional_put

    refusing = FakeS3()
    store = S3Store("b", refusing)
    ensure_conditional_put(store)
    assert refusing.puts == 2 and refusing.deleted
    puts = refusing.puts
    ensure_conditional_put(store)
    assert refusing.puts == puts
    # A new store wrapper around the same client reuses the per-process cache.
    ensure_conditional_put(S3Store("b", refusing))
    assert refusing.puts == puts
    ignoring = FakeS3(ignore_header=True)
    with pytest.raises(CommandError, match="ignores If-None-Match"):
        ensure_conditional_put(S3Store("b", ignoring))
    assert ignoring.deleted


def test_id_assign_probes_conditional_put_and_reuses_the_process_cache(monkeypatch, capsys, no_sleep):
    from materialize.storage import S3Store

    client = FakeS3()
    monkeypatch.setattr("materialize.storage.open_mode", lambda *args, **kwargs: (S3Store("b", client), None))
    capsys.readouterr()
    assert main(["id", "assign", "wide_door", "--code", "WD"]) == 0
    assert client.puts >= 2 and client.deleted
    puts = client.puts
    monkeypatch.setattr("materialize.storage.open_mode", lambda *args, **kwargs: (S3Store("b", client), None))
    capsys.readouterr()
    assert main(["id", "assign", "wide_door"]) == 0
    assert client.puts == puts


def test_s3_put_if_absent_retries_a_409_and_gives_up_after_a_bound(no_sleep):
    from botocore.exceptions import ClientError
    from materialize.storage import S3Store

    client = FakeS3(conflicts=2)
    S3Store("b", client).put_if_absent("ids/issued/x.json", b"{}")
    assert client.puts == 3 and client.objects["ids/issued/x.json"] == b"{}"
    stuck = FakeS3(conflicts=99)
    with pytest.raises(ClientError):
        S3Store("b", stuck).put_if_absent("ids/issued/x.json", b"{}")
    assert stuck.puts == 4


def test_s3_put_if_absent_detects_a_backend_that_ignores_if_none_match(no_sleep):
    from materialize.storage import S3Store

    ignoring = FakeS3(ignore_header=True)
    store = S3Store("b", ignoring)
    store.put_if_absent("ids/issued/x.json", b"first")
    with pytest.raises(FileExistsError):
        store.put_if_absent("ids/issued/x.json", b"second")
    assert ignoring.objects["ids/issued/x.json"] == b"first"
    with pytest.raises(CommandError, match="ignore If-None-Match"):
        S3Store("b", FakeS3(drop_writes=True)).put_if_absent("ids/issued/y.json", b"{}")


def test_doctor_probes_conditional_put():
    from materialize.doctor import _conditional_put_check

    refusing, ignoring = FakeS3(), FakeS3(ignore_header=True)
    for client in (refusing, ignoring):
        client.put_object("b", "k", b"probe")
    assert _conditional_put_check(refusing, "b", "k")["ok"] is True
    assert _conditional_put_check(ignoring, "b", "k")["ok"] is False
