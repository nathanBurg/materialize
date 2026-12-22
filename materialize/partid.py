"""Part and slice IDs: PART-REV-SLICECHK, for example AB-A-7K3QMZ.

PART is a registry code of 2 to 4 characters. REV is one character. SLICE is
5 characters of a base-30 encoding of sha256(cad_commit + "\\n" + settings_hash),
least significant digit first, so a longer SLICE starts with the shorter one.
CHK is a Verhoeff-style check character over PART, REV, and SLICE. Hyphens are separators.
"""

import hashlib
import re
from dataclasses import dataclass

ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
BASE = len(ALPHABET)
SLICE_LENGTH = 5
MAX_SLICE_LENGTH = 12
# Check character: a Verhoeff-style check over the dihedral group of order 30, with
# one glyph per group element. Each position applies a power of SIGMA, so every
# single wrong glyph and every swap of neighbouring glyphs changes the result.
SIGMA = (26, 11, 5, 17, 29, 21, 2, 27, 20, 1, 3, 0, 14, 12, 18, 6, 7, 23, 4, 10, 19, 15, 16, 24, 8, 9, 22, 25, 28, 13)
_HALF = BASE // 2
_PART = re.compile(f"[{ALPHABET}]{{2,4}}")


class PartIdError(ValueError):
    pass


@dataclass(frozen=True)
class PartId:
    code: str
    rev: str
    slice: str
    check: str

    def __str__(self) -> str:
        return f"{self.code}-{self.rev}-{self.slice}{self.check}"


def _multiply(x: int, y: int) -> int:
    """Product in the dihedral group of order 30. Elements below 15 are rotations."""
    a, flip_a = x % _HALF, x // _HALF
    b, flip_b = y % _HALF, y // _HALF
    return (a + (-b if flip_a else b)) % _HALF + _HALF * (flip_a ^ flip_b)


def _inverse(x: int) -> int:
    return next(y for y in range(BASE) if _multiply(x, y) == 0)


def _powers(count: int) -> list[tuple[int, ...]]:
    result = [tuple(range(BASE))]
    for _ in range(count):
        result.append(tuple(SIGMA[value] for value in result[-1]))
    return result


_POWERS = _powers(4 + 1 + MAX_SLICE_LENGTH + 1)


def check_code(part: str, rev: str, slice_: str) -> str:
    """Check glyph for PART+REV+SLICE. The check itself sits at position zero."""
    body = part + rev + slice_
    product = 0
    for position, char in enumerate(reversed(body), 1):
        product = _multiply(product, _POWERS[position][ALPHABET.index(char)])
    return ALPHABET[_inverse(product)]


def validate_code(code: str) -> str:
    code = str(code or "").upper()
    if not code.isascii() or not _PART.fullmatch(code):
        raise PartIdError(f"part code {code!r} must be 2 to 4 characters from {ALPHABET}")
    return code


def validate_rev(rev: str) -> str:
    rev = str(rev or "").upper()
    if not rev.isascii() or len(rev) != 1 or rev not in ALPHABET:
        raise PartIdError(f"revision {rev!r} must be one character from {ALPHABET}")
    return rev


def slice_suffix(cad_commit: str, settings_hash: str, length: int = SLICE_LENGTH) -> str:
    if not SLICE_LENGTH <= length <= MAX_SLICE_LENGTH:
        raise PartIdError(f"slice length must be {SLICE_LENGTH} to {MAX_SLICE_LENGTH}")
    digest = hashlib.sha256(f"{cad_commit}\n{settings_hash}".encode()).digest()
    value = int.from_bytes(digest, "big")
    chars = []
    for _ in range(length):
        value, digit = divmod(value, BASE)
        chars.append(ALPHABET[digit])
    return "".join(chars)


def make_id(code: str, rev: str, cad_commit: str, settings_hash: str, length: int = SLICE_LENGTH) -> PartId:
    code, rev = validate_code(code), validate_rev(rev)
    suffix = slice_suffix(cad_commit, settings_hash, length)
    return PartId(code, rev, suffix, check_code(code, rev, suffix))


def parse_id(text: str) -> PartId:
    """Parse and check an ID. Raises PartIdError for any malformed or mistyped ID."""
    parts = str(text if text is not None else "").strip().upper().split("-")
    if len(parts) != 3:
        raise PartIdError("an ID has the form PART-REV-SLICECHK")
    code, rev, tail = parts
    code, rev = validate_code(code), validate_rev(rev)
    bad = sorted({char for char in tail if not char.isascii() or char not in ALPHABET})
    if bad:
        raise PartIdError(f"character {bad[0]!r} is not in the ID alphabet")
    if not SLICE_LENGTH + 1 <= len(tail) <= MAX_SLICE_LENGTH + 1:
        raise PartIdError(f"SLICECHK must be {SLICE_LENGTH + 1} to {MAX_SLICE_LENGTH + 1} characters")
    suffix, check = tail[:-1], tail[-1]
    if check != check_code(code, rev, suffix):
        raise PartIdError("check character does not match")
    return PartId(code, rev, suffix, check)


def suggest_codes(name: str):
    """Candidate part codes for a part name: initials first, then prefixes."""
    words = [word for word in re.split(r"[^A-Za-z0-9]+", name.upper()) if word]
    seen = set()

    def keep(text):
        return "".join(char for char in text if char in ALPHABET)

    initials = keep("".join(word[0] for word in words))
    letters = keep("".join(words))
    for candidate in [initials[:4]] + [letters[:size] for size in (2, 3, 4)]:
        if candidate not in seen and _PART.fullmatch(candidate):
            seen.add(candidate)
            yield candidate
