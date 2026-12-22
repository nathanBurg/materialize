"""Functional feature declared on a part module.

`thickness_axis` is the direction through the bending thickness. `z` means
the part flexes across print layers.
"""

from dataclasses import dataclass
from typing import Optional

from materialize.errors import CommandError

KINDS = ("compliant_clamp", "flexure", "snap_fit", "press_fit")


@dataclass(frozen=True)
class FunctionSpec:
    name: str
    kind: str
    load_path: str
    material: str
    orientation: str
    thickness_axis: str = "y"
    safety_factor: float = 1.5
    length_mm: float = 0.0
    width_mm: float = 0.0
    thickness_mm: float = 0.0
    gap_mm: float = 0.0
    count: int = 2
    fastener_max_force_n: float = 0.0
    screw_diameter_mm: float = 3.0
    screw_hole_mm: float = 3.2
    torque_nm: float = 0.2
    torque_coefficient: float = 0.2
    tube_od_mm: float = 0.0
    # Assumption, not a measurement of this part or of the screw head.
    # 0.25 is a mid value for dry PLA on a smooth metal or plastic tube.
    # Published PLA friction spans roughly 0.1 to 0.4. Screw-head friction
    # is a different number and is not this field.
    friction: float = 0.25
    # Declared diameter tolerance. None means the bore was not measured and
    # is not given an assumed oversize. Both signs are solved when it is set.
    bore_tolerance_mm: Optional[float] = None
    tube_tolerance_mm: float = 0.05
    # Measured printed bore and slot gap. Grip stays unverified until both are set.
    measured_bore_diameter_mm: Optional[float] = None
    measured_slot_gap_mm: Optional[float] = None
    required_grip_n: float = 0.0
    required_torque_nmm: float = 0.0
    load_n: float = 0.0
    min_deflection_mm: float = 0.0
    insertion_mm: float = 0.0
    retention_mm: float = 0.0
    retention_force_n: float = 0.0
    diameter_mm: float = 0.0
    interference_mm: float = 0.0

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise CommandError(f"{self.name} kind must be one of {', '.join(KINDS)}")
        if not self.load_path.strip():
            raise CommandError(f"{self.name} needs a load path")
        if not self.orientation.strip():
            raise CommandError(f"{self.name} needs a print orientation")
        axis = self.thickness_axis.strip().lower()
        if axis not in {"x", "y", "z"}:
            raise CommandError(f"{self.name} thickness_axis must be x, y, or z")
        object.__setattr__(self, "thickness_axis", axis)
        if self.safety_factor < 1.0:
            raise CommandError(f"{self.name} safety factor must be at least 1")
