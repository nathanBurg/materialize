"""Euler-Bernoulli cantilever: closed form and a local beam-element FEA.

No mesh leaves the machine. The element stiffness is the standard 4-DOF
Hermite beam, which matches the closed form for an end load.
"""


def second_moment(width_mm: float, thickness_mm: float) -> float:
    return width_mm * thickness_mm**3 / 12.0


def tip_deflection(force_n: float, length_mm: float, modulus_mpa: float, inertia_mm4: float) -> float:
    return force_n * length_mm**3 / (3.0 * modulus_mpa * inertia_mm4)


def force_for_deflection(deflection_mm: float, length_mm: float, modulus_mpa: float, inertia_mm4: float) -> float:
    return deflection_mm * 3.0 * modulus_mpa * inertia_mm4 / length_mm**3


def bending_stress(force_n: float, length_mm: float, thickness_mm: float, inertia_mm4: float) -> float:
    moment = force_n * length_mm
    return moment * (thickness_mm / 2.0) / inertia_mm4


def fea_cantilever(
    length_mm: float,
    modulus_mpa: float,
    inertia_mm4: float,
    force_n: float,
    elements: int = 8,
) -> dict:
    """Linear static beam FEA. Returns tip deflection (mm) and root moment (N*mm)."""
    count = int(elements)
    if count < 1:
        raise ValueError("elements must be positive")
    length_e = length_mm / count
    stiffness = modulus_mpa * inertia_mm4
    ndof = 2 * (count + 1)
    matrix = [[0.0] * ndof for _ in range(ndof)]
    scale = stiffness / length_e**3
    length = length_e
    local = (
        (12.0, 6.0 * length, -12.0, 6.0 * length),
        (6.0 * length, 4.0 * length * length, -6.0 * length, 2.0 * length * length),
        (-12.0, -6.0 * length, 12.0, -6.0 * length),
        (6.0 * length, 2.0 * length * length, -6.0 * length, 4.0 * length * length),
    )
    for element in range(count):
        dofs = (2 * element, 2 * element + 1, 2 * element + 2, 2 * element + 3)
        for row in range(4):
            for col in range(4):
                matrix[dofs[row]][dofs[col]] += scale * local[row][col]
    free = list(range(2, ndof))
    reduced = [[matrix[row][col] for col in free] for row in free]
    load = [0.0] * len(free)
    load[free.index(2 * count)] = force_n
    solved = _solve(reduced, load)
    full = [0.0] * ndof
    for index, value in zip(free, solved):
        full[index] = value
    root_moment = sum(matrix[1][col] * full[col] for col in range(ndof))
    return {
        "elements": count,
        "tip_mm": full[2 * count],
        "root_moment_nmm": root_moment,
        "solver": "local-euler-bernoulli",
    }


def _solve(matrix: list[list[float]], load: list[float]) -> list[float]:
    size = len(load)
    rows = [list(matrix[index]) + [load[index]] for index in range(size)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda row: abs(rows[row][col]))
        if abs(rows[pivot][col]) < 1e-12:
            raise ValueError("beam stiffness is singular")
        rows[col], rows[pivot] = rows[pivot], rows[col]
        scale = rows[col][col]
        for index in range(col, size + 1):
            rows[col][index] /= scale
        for row in range(size):
            if row == col:
                continue
            factor = rows[row][col]
            if factor == 0.0:
                continue
            for index in range(col, size + 1):
                rows[row][index] -= factor * rows[col][index]
    return [rows[index][size] for index in range(size)]
