"""Process spec declared next to a part.

The solid does not carry threads, tolerances, or which faces matter. The
design code declares that intent here, and the bundle copies it onto the
manifest. Geometry stays the source of the shape; this stays the source of
the callouts.
"""

from dataclasses import dataclass, replace

from materialize.manufacture.errors import ManufactureError

PROCESSES = ("cnc_milling", "plate_cutting")
THREAD_KINDS = ("tapped", "threaded")


@dataclass(frozen=True)
class ThreadSpec:
    """A thread the solid does not model.

    `thread` is the callout, for example ``M3x0.5``. `depth_mm` is the thread
    depth, not the drill depth. `tapped` is a thread cut into a hole in this
    part. `threaded` is any other thread on the part (an external thread, or
    a thread made in a later operation).
    """

    thread: str
    depth_mm: float
    kind: str = "tapped"
    note: str = ""

    def __post_init__(self) -> None:
        thread = str(self.thread).strip()
        if not thread:
            raise ManufactureError("thread callout is empty")
        if self.kind not in THREAD_KINDS:
            raise ManufactureError(f"thread kind must be one of {', '.join(THREAD_KINDS)}")
        depth = _positive(self.depth_mm, "thread depth")
        note = str(self.note)
        object.__setattr__(self, "thread", thread)
        object.__setattr__(self, "depth_mm", depth)
        object.__setattr__(self, "note", note)

    def to_json(self) -> dict:
        return {
            "kind": self.kind,
            "thread": self.thread,
            "depth_mm": self.depth_mm,
            "note": self.note,
        }


@dataclass(frozen=True)
class ProcessSpec:
    """How one finished part should be made.

    `process` is ``cnc_milling`` or ``plate_cutting``. `stock_thickness_mm`
    is the plate the shop starts from. For a flat plate it is also the part
    thickness. `design_version` is the design's own revision; leave it empty
    to record the git sha instead.
    """

    process: str
    material: str
    stock_thickness_mm: float
    finish: str
    threads: tuple[ThreadSpec, ...] = ()
    tolerance_notes: tuple[str, ...] = ()
    critical_faces: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    design_id: str = ""
    design_version: str = ""

    def __post_init__(self) -> None:
        if self.process not in PROCESSES:
            raise ManufactureError(
                f"process must be one of {', '.join(PROCESSES)}, got {self.process!r}"
            )
        material = str(self.material).strip()
        finish = str(self.finish).strip()
        if not material:
            raise ManufactureError("material is empty")
        if not finish:
            raise ManufactureError("finish is empty")
        design_id = str(self.design_id).strip()
        if any(ch in design_id for ch in "/\\"):
            raise ManufactureError("design_id cannot contain a path separator")
        object.__setattr__(self, "material", material)
        object.__setattr__(self, "finish", finish)
        object.__setattr__(self, "stock_thickness_mm", _positive(self.stock_thickness_mm, "stock thickness"))
        object.__setattr__(self, "threads", _as_threads(self.threads))
        object.__setattr__(self, "tolerance_notes", _as_strings(self.tolerance_notes, "tolerance_notes"))
        object.__setattr__(self, "critical_faces", _as_strings(self.critical_faces, "critical_faces"))
        object.__setattr__(self, "notes", _as_strings(self.notes, "notes"))
        object.__setattr__(self, "design_id", design_id)
        object.__setattr__(self, "design_version", str(self.design_version).strip())

    def features(self) -> dict:
        return {
            "threads": [thread.to_json() for thread in self.threads],
            "tolerance_notes": list(self.tolerance_notes),
            "critical_faces": list(self.critical_faces),
            "notes": list(self.notes),
        }


def spec_from_module(module, params: dict) -> ProcessSpec:
    """Read ``process_spec(**params)`` or a ``PROCESS`` constant from a part module."""
    if hasattr(module, "process_spec"):
        try:
            spec = module.process_spec(**params)
        except TypeError as exc:
            raise ManufactureError(f"process_spec rejected params: {exc}") from exc
    elif hasattr(module, "PROCESS"):
        spec = module.PROCESS
    else:
        raise ManufactureError(f"{getattr(module, '__file__', module)} must define process_spec or PROCESS")
    if not isinstance(spec, ProcessSpec):
        raise ManufactureError("process spec must be a ProcessSpec")
    if not spec.design_id:
        name = str(getattr(module, "PART_NAME", "") or "").strip()
        if not name:
            raise ManufactureError("process spec needs a design_id or PART_NAME")
        spec = replace(spec, design_id=name)
    return spec


def _positive(value, label: str) -> float:
    number = _finite(value, label)
    if number <= 0:
        raise ManufactureError(f"{label} must be positive")
    return number


def _finite(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ManufactureError(f"{label} must be a number")
    number = float(value)
    if number != number or number in {float("inf"), float("-inf")}:
        raise ManufactureError(f"{label} must be finite")
    return number


def _as_strings(value, field: str) -> tuple[str, ...]:
    if isinstance(value, str):
        raise ManufactureError(f"{field} must be a list of strings")
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ManufactureError(f"{field} must be a list of strings") from exc
    cleaned = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ManufactureError(f"{field} must be non-empty strings")
        cleaned.append(item.strip())
    return tuple(cleaned)


def _as_threads(value) -> tuple[ThreadSpec, ...]:
    if isinstance(value, ThreadSpec):
        value = (value,)
    if isinstance(value, str):
        raise ManufactureError("threads must be a list of ThreadSpec")
    try:
        items = tuple(value)
    except TypeError as exc:
        raise ManufactureError("threads must be a list of ThreadSpec") from exc
    for item in items:
        if not isinstance(item, ThreadSpec):
            raise ManufactureError("threads must be ThreadSpec values")
    return items
