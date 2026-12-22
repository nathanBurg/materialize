"""Nominal moduli for the local beam check.

These are repeatable printed-part values for the verifier. They are not a
substitute for a datasheet on a flight part. Units are MPa (N/mm^2).
"""

MATERIALS = {
    "pla": {"modulus_mpa": 3500.0, "yield_mpa": 50.0},
    "petg": {"modulus_mpa": 2100.0, "yield_mpa": 50.0},
    "pet-cf": {"modulus_mpa": 6000.0, "yield_mpa": 70.0},
}


def material(name: str) -> dict:
    from materialize.errors import CommandError

    key = str(name).strip().lower()
    if key not in MATERIALS:
        known = ", ".join(sorted(MATERIALS))
        raise CommandError(f"unknown material {name}; use one of {known}")
    return MATERIALS[key]
