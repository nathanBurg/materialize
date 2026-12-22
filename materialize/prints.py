"""Local print queue. Derive inventory from plate outcomes and reported losses."""

import json
from collections import Counter
from pathlib import Path

from materialize.errors import CommandError
from materialize.qa.assembly import check_plates, parse_plates

TRANSITIONS = {
    "planned": {"sliced", "held", "superseded"},
    "sliced": {"gated", "held", "superseded"},
    "gated": {"printing", "held", "superseded"},
    "held": {"planned", "sliced", "gated", "superseded"},
    "printing": {"done", "failed"},
    "done": set(),
    "failed": set(),
    "superseded": set(),
}


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise CommandError(f"provide a nonblank {field} without surrounding spaces")


def _quantity(qty):
    if type(qty) is not int or qty <= 0:
        raise CommandError("quantity must be a positive integer")


def manual_groups(root: Path) -> list[Counter]:
    groups = []
    for path in sorted(root.glob("assemblies/*/manual/manual.md")):
        rows = parse_plates(path.read_text(encoding="utf-8"))
        findings = check_plates(rows)
        if findings:
            raise CommandError(f"{path}: {findings[0]['message']}")
        plates = {}
        for row in rows:
            plates.setdefault(row["plate"], Counter()).update(row["parts"])
        groups.extend(plates.values())
    return groups


def plan(data, groups, name, parts, revision=None):
    if name in data["plates"]:
        raise CommandError(f"plate {name} already exists")
    if groups:
        if not any(parts.keys() <= group.keys() for group in groups):
            raise CommandError("choose parts from a single manual plate")
    elif missing := parts.keys() - data["required"].keys():
        raise CommandError(f"declare requirements first for {sorted(missing)}")
    plate = {"state": "planned", "parts": parts, "revision": revision}
    _validate_plate(name, plate)
    data["plates"][name] = plate


def _validate_plate(name, plate):
    _text(name, "plate ID")
    state = plate["state"]
    if state not in TRANSITIONS:
        raise CommandError(f"unknown plate state {state}")
    if not isinstance(plate["parts"], dict) or not plate["parts"]:
        raise CommandError(f"plate {name} needs parts")
    for part, qty in plate["parts"].items():
        _text(part, "part")
        _quantity(qty)
    if plate.get("revision") is not None:
        _text(plate["revision"], "CAD revision")
    if state in {"held", "failed", "superseded"}:
        _text(plate.get("reason"), "reason")
    if state == "held":
        _text(plate.get("held_by"), "holder (--by)")
        if plate.get("resume") not in {"planned", "sliced", "gated"}:
            raise CommandError(f"invalid resume state for {name}")


def transition(data, name, state, reason=None, by=None):
    if name not in data["plates"]:
        raise CommandError(f"unknown plate {name}")
    plate = data["plates"][name]
    old = plate["state"]
    if state not in TRANSITIONS[old]:
        raise CommandError(f"cannot move {name} from {old} to {state}")
    if old == "held" and state not in {plate["resume"], "superseded"}:
        raise CommandError(f"release {name} to {plate['resume']}")
    updated = {"state": state, "parts": plate["parts"], "revision": plate.get("revision")}
    if state == "held":
        updated.update(held_by=by, resume=old)
    elif by is not None:
        raise CommandError("--by is only for held plates")
    if state in {"held", "failed", "superseded"}:
        updated["reason"] = reason
    elif reason is not None:
        raise CommandError(f"{state} does not take a reason")
    _validate_plate(name, updated)
    data["plates"][name] = updated


def inventory(data, groups) -> dict:
    required = Counter()
    if groups:
        for group in groups:
            required.update(group)
    else:
        required.update(data["required"])
    result = {}

    def entry(part):
        return result.setdefault(part, {
            "required": required[part], "good": 0, "failed": 0, "superseded": 0, "losses": [],
        })

    for part, qty in required.items():
        _text(part, "part")
        _quantity(qty)
        entry(part)
    for name, plate in data["plates"].items():
        _validate_plate(name, plate)
        state = plate["state"]
        for part, qty in plate["parts"].items():
            row = entry(part)
            if state == "done":
                row["good"] += qty
            elif state in {"failed", "superseded"}:
                row[state] += qty
                row["losses"].append({
                    "plate": name, "kind": state, "qty": qty,
                    "reason": plate["reason"], "revision": plate.get("revision"),
                })
    for loss in data["losses"]:
        part, qty, kind = loss["part"], loss["qty"], loss["kind"]
        _text(part, "part")
        _quantity(qty)
        _text(loss.get("reason"), "reason")
        if loss.get("revision") is not None:
            _text(loss["revision"], "CAD revision")
        if kind not in {"failed", "superseded"}:
            raise CommandError(f"invalid loss kind {kind}")
        row = entry(part)
        if qty > row["good"]:
            raise CommandError(f"only {row['good']} good {part} available")
        row["good"] -= qty
        row[kind] += qty
        row["losses"].append(loss)
    for row in result.values():
        row["needed"] = max(0, row["required"] - row["good"])
    return result


class LocalTracker:
    """Keep file operations separate from inventory and queue rules."""

    def __init__(self, root: Path):
        self.path = root / "prints.json"

    def read(self):
        if not self.path.exists():
            return {"required": {}, "plates": {}, "losses": []}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not (isinstance(data, dict) and isinstance(data.get("required"), dict)
                and isinstance(data.get("plates"), dict) and isinstance(data.get("losses"), list)):
            raise CommandError("invalid prints.json: expected required, plates and losses")
        return data

    def update(self, change):
        # Exclusive staging serializes local read/modify/write operations.
        staged = self.path.with_suffix(".json.tmp")
        try:
            handle = staged.open("x", encoding="utf-8")
        except FileExistsError:
            raise CommandError(f"tracker busy, check {staged}") from None
        try:
            with handle:
                data = self.read()
                result = change(data)
                json.dump(data, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            staged.replace(self.path)
            return result
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
