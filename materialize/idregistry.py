"""Registry of part codes and issued slice IDs, kept in the artifact store.

Every record is its own object that is written once with put_if_absent, so the
registry works the same on a local root and on S3 or R2 and never overwrites.

    ids/parts/<CODE>.json     code -> part name
    ids/names/<part>.json     part name -> code
    ids/issued/<ID>.json      full ID -> part, rev, CAD file, commit, settings hash
"""

import hashlib
import json
import re
import time
from datetime import datetime, timezone

from materialize import partid
from materialize.errors import CommandError
PREFIX = "ids"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
READ_TRIES = 20
IDENTITY = ("part", "rev", "cad_commit", "settings_hash")


def slice_settings_hash(slice_record: dict) -> str:
    """Hash of everything that decides what the slicer produces, and nothing else.

    That is the sliced model (`model_sha256`), the printer, each pinned profile, the
    overrides, the bed, the Orca version, and the bosses.
    """
    canonical = {
        "model_sha256": slice_record.get("model_sha256"),
        "printer": slice_record.get("printer"),
        "profiles": slice_record.get("profiles") or {},
        "process_overrides": slice_record.get("process_overrides") or {},
        "bed_type": slice_record.get("bed_type"),
        "orca": slice_record.get("orca"),
        "bosses": slice_record.get("bosses") or [],
    }
    body = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


class Registry:
    def __init__(self, store):
        self.store = store

    def _read(self, key: str) -> dict | None:
        """The record, or None when absent. A record that is empty or half written is retried briefly."""
        for attempt in range(READ_TRIES):
            data = self.store.read(key)
            if data is None:
                return None
            try:
                return json.loads(data)
            except ValueError:
                time.sleep(0.05 * min(attempt + 1, 4))
        raise CommandError(f"registry record {key} is unreadable")

    def _claim(self, key: str, record: dict) -> dict | None:
        """Write the record when the key is free. Return the record already there otherwise."""
        existing = self._read(key)
        if existing is not None:
            return existing
        body = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()
        try:
            self.store.put_if_absent(key, body)
        except Exception:
            existing = self._read(key)
            if existing is None:
                raise
            return existing
        return None

    def code_for(self, part: str) -> str | None:
        record = self._read(self._name_key(part))
        return record["code"] if record else None

    def part_for(self, code: str) -> str | None:
        """The part that owns a code. A reservation that no part claimed owns nothing."""
        record = self._read(f"{PREFIX}/parts/{_code(code)}.json")
        if record and self.code_for(record["part"]) == record["code"]:
            return record["part"]
        return None

    def assign(self, part: str, code: str | None = None) -> str:
        """Give a part its code once. The same part always gets the same code back."""
        key = self._name_key(part)
        current = self._read(key)
        if current is not None:
            if code and _code(code) != current["code"]:
                raise CommandError(f"{part} already has code {current['code']}")
            return current["code"]
        candidates = [_code(code)] if code else list(partid.suggest_codes(part))
        for candidate in candidates:
            reserved = f"{PREFIX}/parts/{candidate}.json"
            taken = self._claim(reserved, {"code": candidate, "part": part})
            if taken is None or taken["part"] == part:
                break
            if code:
                raise CommandError(f"code {candidate} belongs to {taken['part']}")
        else:
            raise CommandError(f"no free code for {part}; pass --code with 2 to 4 characters from {partid.ALPHABET}")
        mine = self._claim(key, {"code": candidate, "part": part})
        if mine is None or mine["code"] == candidate:
            return candidate
        # Another writer gave this part a different code first. Release the reservation made here.
        if taken is None:
            try:
                self.store.delete(reserved)
            except Exception:
                pass  # part_for ignores a reservation that no part claimed
        if code:
            raise CommandError(f"{part} was assigned code {mine['code']} by another writer")
        return mine["code"]

    def issue(self, part: str, rev: str, cad_file: str, cad_commit: str, settings_hash: str,
              artifacts: dict | None = None) -> tuple[dict, bool]:
        """Return (record, created). The same identity always returns the same ID.

        A different (commit, settings) pair, where settings cover the model, that lands on a taken ID gets the next
        longer SLICE. Nothing is ever overwritten.
        """
        code = self.code_for(part)
        if code is None:
            raise CommandError(f"{part} has no part code; run id assign first")
        rev = _rev(rev)
        identity = {"part": part, "rev": rev, "cad_commit": cad_commit, "settings_hash": settings_hash}
        for length in range(partid.SLICE_LENGTH, partid.MAX_SLICE_LENGTH + 1):
            pid = partid.make_id(code, rev, cad_commit, settings_hash, length)
            record = {
                "schema": 1,
                "id": str(pid),
                "code": code,
                "cad_file": cad_file,
                "artifacts": artifacts or {},
                "issued_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                **identity,
            }
            existing = self._claim(f"{PREFIX}/issued/{pid}.json", record)
            if existing is None:
                return record, True
            if all(existing.get(name) == identity[name] for name in IDENTITY):
                return existing, False
        raise CommandError("no free slice suffix up to the maximum length")

    def get(self, text: str) -> dict | None:
        return self._read(f"{PREFIX}/issued/{partid.parse_id(text)}.json")

    def list(self, part: str | None = None) -> list[dict]:
        records = []
        for item in self.store.list_objects(f"{PREFIX}/issued/"):
            if not item.key.endswith(".json"):
                continue
            record = self._read(item.key)
            if record and (part is None or record["part"] == part):
                records.append(record)
        return sorted(records, key=lambda record: (record["part"], record["issued_at"], record["id"]))

    def _name_key(self, part: str) -> str:
        if not isinstance(part, str) or not NAME.fullmatch(part):
            raise CommandError(f"part name {part!r} must be 1 to 100 characters of letters, digits, dot, dash, or underscore")
        return f"{PREFIX}/names/{part}.json"


def _code(code: str) -> str:
    try:
        return partid.validate_code(code)
    except partid.PartIdError as exc:
        raise CommandError(str(exc)) from exc


def _rev(rev: str) -> str:
    try:
        return partid.validate_rev(rev)
    except partid.PartIdError as exc:
        raise CommandError(str(exc)) from exc
