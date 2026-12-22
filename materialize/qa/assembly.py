"""Assembly manual, plate grouping, keep-outs, and interference.

The manual is the source of truth for which parts share a plate and the
order they are assembled. A plate holds one mating assembly. A clearance
result that ignored purchased-part keep-outs does not pass.
"""

from materialize.errors import CommandError


def parse_plates(markdown: str) -> list[dict]:
    """Read plate rows. A table is a plate table only after a ``Plate`` header.

    A bill of materials uses the same markdown table shape and is not a plate.
    """
    rows = []
    in_plate_table = False
    for line in markdown.splitlines():
        text = line.strip()
        if not text.startswith("|"):
            in_plate_table = False
            continue
        cells = [cell.strip() for cell in text.strip("|").split("|")]
        if len(cells) < 3:
            in_plate_table = False
            continue
        if cells[0].lower() == "plate":
            in_plate_table = True
            continue
        if set(cells[0]) <= {"-", ":"} or not in_plate_table:
            continue
        parts = [part.strip() for part in cells[2].split(",") if part.strip() and part.strip().lower() != "none"]
        rows.append({"plate": cells[0], "assembly": cells[1], "parts": parts})
    return rows


def check_plates(rows: list[dict]) -> list[dict]:
    findings = []
    assemblies_on_plate: dict[str, set[str]] = {}
    for row in rows:
        if not row["assembly"]:
            findings.append(_error("plates", f"plate {row['plate']} has no assembly"))
            continue
        assemblies_on_plate.setdefault(row["plate"], set()).add(row["assembly"])
        if not row["parts"]:
            findings.append(_error("plates", f"plate {row['plate']} lists no parts"))
    for plate, names in assemblies_on_plate.items():
        if len(names) > 1:
            joined = ", ".join(sorted(names))
            findings.append(
                _error(
                    "plates",
                    f"plate {plate} mixes assemblies ({joined}). "
                    "Plates group parts that mate into one assembly, and are not packed to fill the bed.",
                )
            )
    return findings


def check_plate_grouping(rows: list[dict], component_names: list[str]) -> list[dict]:
    """The plate table has to name the assembly components, and only those."""
    if not component_names:
        return []
    findings = []
    listed: list[str] = []
    for row in rows:
        for name in row["parts"]:
            listed.append(name)
            if name not in component_names:
                findings.append(
                    _error(
                        "plates",
                        f"plate {row['plate']} lists {name}, which is not an assembly component",
                    )
                )
    for name in component_names:
        if name not in listed:
            findings.append(
                _error("plates", f"assembly component {name} is missing from the plate table")
            )
    return findings


def check_manual(markdown: str, part_names: list[str]) -> list[dict]:
    findings = []
    steps = _steps(markdown)
    if not findings and not steps:
        findings.append(_error("manual", "manual has no numbered steps"))
    seen = set()
    for step in steps:
        for field in ("parts", "fasteners", "tools", "glue", "inserts", "new", "insertion"):
            if field not in step:
                findings.append(_error("manual", f"step {step.get('title', '?')} is missing {field}"))
        if step.get("reachable", "yes").lower() in {"no", "false"}:
            findings.append(
                _error(
                    "manual",
                    f"step {step.get('title', '?')} cannot be assembled from the current parts",
                )
            )
        for name in step.get("parts", []):
            if name.lower() == "none":
                continue
            seen.add(name)
            if part_names and name not in part_names:
                findings.append(_error("manual", f"step lists {name}, which is not in the CAD"))
        for name in step.get("new", []):
            if name.lower() != "none":
                seen.add(name)
    for name in part_names:
        if name not in seen:
            findings.append(_error("manual", f"CAD part {name} is missing from the manual"))
    return findings


def clearance(parts, keepouts, purchased: list[str] | None = None) -> list[dict]:
    """All-pairs interference. Purchased parts require keep-out bodies."""
    purchased = list(purchased or [])
    findings = []
    missing = [name for name in purchased if not _has_named_keepout(name, keepouts)]
    if missing:
        joined = ", ".join(missing)
        findings.append(
            _error(
                "keepout",
                f"each purchased part needs its own keep-out (missing: {joined})",
            )
        )
        if not keepouts:
            return findings
    bodies = [(label_of(part), part, "part") for part in parts]
    bodies.extend((label_of(item), item, "keepout") for item in keepouts)
    for index, (left_name, left, left_kind) in enumerate(bodies):
        for right_name, right, right_kind in bodies[index + 1 :]:
            if left_kind == "keepout" and right_kind == "keepout":
                continue
            # An insert envelope occupies the hole in its own boss. That overlap
            # is the insert, not a clash. A keep-out names its owner part.
            if _owned_by(left, left_kind, right_name) or _owned_by(right, right_kind, left_name):
                continue
            # An insert modeled at its outside diameter is larger than the
            # printed hole, so it bites its own boss (an M3 is 28.27 mm^3).
            # The center of that keep-out sits in the hole, not in plastic.
            if left_kind == "keepout" and right_kind == "part" and _center_in_void(left, right):
                continue
            if right_kind == "keepout" and left_kind == "part" and _center_in_void(right, left):
                continue
            volume = _overlap(left, right)
            if volume <= 0.01:
                continue
            findings.append(
                _error(
                    "interference",
                    f"{left_name} intersects {right_name} by {volume:.2f} mm^3",
                )
            )
    return findings


def label_of(solid) -> str:
    return str(getattr(solid, "label", "") or "part")


def _owner(solid) -> str:
    return str(getattr(solid, "owner", "") or "").strip().lower()


def _owned_by(solid, kind: str, other_name: str) -> bool:
    if kind != "keepout":
        return False
    owner = _owner(solid)
    return bool(owner) and owner == other_name.strip().lower()


def _has_named_keepout(name: str, keepouts) -> bool:
    wanted = name.strip().lower()
    if not wanted:
        return False
    for item in keepouts:
        label = label_of(item).strip().lower()
        if label == wanted or label.startswith(wanted + " ") or label.startswith(wanted + "-"):
            return True
    return False


def _steps(markdown: str) -> list[dict]:
    steps = []
    current = None
    for line in markdown.splitlines():
        text = line.strip()
        if text.startswith("### "):
            if current:
                steps.append(current)
            current = {"title": text[4:].strip()}
            continue
        if current is None or not text.startswith("- "):
            continue
        body = text[2:]
        if ":" not in body:
            continue
        key, value = body.split(":", 1)
        key = key.strip().lower()
        values = [item.strip() for item in value.split(",") if item.strip()]
        if key in {"parts", "fasteners", "tools", "glue", "inserts", "new"}:
            current[key] = values
        else:
            current[key] = value.strip()
    if current:
        steps.append(current)
    return steps


def _center_in_void(keepout, part) -> bool:
    try:
        box = keepout.bounding_box()
        part_box = part.bounding_box()
        cx = (float(box.min.X) + float(box.max.X)) / 2.0
        cy = (float(box.min.Y) + float(box.max.Y)) / 2.0
        cz = (float(box.min.Z) + float(box.max.Z)) / 2.0
        inside = (
            float(part_box.min.X) <= cx <= float(part_box.max.X)
            and float(part_box.min.Y) <= cy <= float(part_box.max.Y)
            and float(part_box.min.Z) <= cz <= float(part_box.max.Z)
        )
    except Exception:
        return False
    if not inside:
        return False
    from build123d import Box, Pos

    return _overlap(part, Pos(cx, cy, cz) * Box(0.3, 0.3, 0.3)) <= 0.0


def _overlap(left, right) -> float:
    try:
        hit = left.intersect(right)
    except Exception as exc:
        raise CommandError(f"interference boolean failed: {exc}") from exc
    if hit is None:
        return 0.0
    volume = getattr(hit, "volume", None)
    if isinstance(volume, (int, float)):
        return float(volume)
    total = 0.0
    for child in list(hit):
        total += float(getattr(child, "volume", 0.0) or 0.0)
    return total


def _error(check: str, message: str) -> dict:
    return {"check": check, "severity": "error", "message": message}
