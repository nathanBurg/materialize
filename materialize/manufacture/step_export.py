"""One solid, in millimeters, as a STEP file.

AP214 is the default. AP242 is written only when this OCCT build round-trips
a solid through that schema: one closed valid solid, same volume, same box.
The product name OCCT appends a counter to is stripped so the same solid
exports the same bytes, matching the timestamp normalization used for print
STEP files.
"""

import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from build123d import Box, import_step
from OCP.IFSelect import IFSelect_ReturnStatus
from OCP.Interface import Interface_Static
from OCP.Message import Message, Message_Gravity
from OCP.STEPControl import STEPControl_Controller, STEPControl_StepModelType, STEPControl_Writer

from materialize.build import normalize_step_bytes
from materialize.glb import atomic_write
from materialize.manufacture.errors import ManufactureError
from materialize.manufacture.geometry import require_one_solid, same_measure

_SCHEMA_TOKEN = {"AP214": "AP214IS", "AP242": "AP242DIS"}
_ap242_ok: bool | None = None


def normalize_schema(schema: str) -> str:
    token = schema.strip().upper()
    if token in {"AP214", "AP214IS"}:
        return "AP214"
    if token in {"AP242", "AP242DIS"}:
        return "AP242"
    raise ManufactureError(f"unknown STEP schema {schema!r}; use AP214 or AP242")


def ap242_supported() -> bool:
    """True when AP242 writes a solid this process can read back unchanged."""
    global _ap242_ok
    if _ap242_ok is not None:
        return _ap242_ok
    _ap242_ok = _probe_ap242()
    return _ap242_ok


def export_step_solid(part, path: Path, schema: str, product_name: str) -> str:
    """Write one solid and re-import it. Returns the schema that was written."""
    schema = normalize_schema(schema)
    if schema == "AP242" and not ap242_supported():
        raise ManufactureError("this OCP/OCCT build does not round-trip AP242 cleanly; use AP214")
    solid = require_one_solid(part)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_path = path.with_suffix(".step.writing")
    wrote = False
    try:
        _write_step(solid, raw_path, schema, _product_token(product_name))
        data = _normalize(raw_path.read_bytes(), _product_token(product_name))
        atomic_write(path, data)
        wrote = True
        imported = require_one_solid(import_step(path))
        same_measure(solid, imported, product_name or "part")
    except ManufactureError:
        if wrote:
            path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        if wrote:
            path.unlink(missing_ok=True)
        raise ManufactureError(f"STEP round-trip failed: {exc}") from exc
    finally:
        raw_path.unlink(missing_ok=True)
    return schema


def _write_step(solid, path: Path, schema: str, product: str) -> None:
    with _quiet_occt():
        STEPControl_Controller.Init_s()
        if not Interface_Static.SetCVal_s("write.step.schema", _SCHEMA_TOKEN[schema]):
            raise ManufactureError(f"OCCT rejected STEP schema {_SCHEMA_TOKEN[schema]}")
        if not Interface_Static.SetCVal_s("write.step.unit", "MM"):
            raise ManufactureError("OCCT rejected millimeter STEP units")
        Interface_Static.SetCVal_s("write.step.product.name", product)
        writer = STEPControl_Writer()
        transferred = writer.Transfer(solid.wrapped, STEPControl_StepModelType.STEPControl_ManifoldSolidBrep)
        if transferred != IFSelect_ReturnStatus.IFSelect_RetDone:
            raise ManufactureError("STEP transfer failed")
        written = writer.Write(str(path))
        if written != IFSelect_ReturnStatus.IFSelect_RetDone:
            raise ManufactureError("STEP write failed")


def _normalize(data: bytes, product: str) -> bytes:
    text = normalize_step_bytes(data).decode("latin-1")
    # OCCT appends " 1", " 2", ... to the product name on every transfer.
    text = re.sub(rf"('{re.escape(product)}) \d+'", r"\1'", text)
    return text.encode("latin-1")


def _product_token(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_.-")
    return cleaned or "part"


def _probe_ap242() -> bool:
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "probe.step"
            solid = require_one_solid(Box(10, 20, 3))
            _write_step(solid, path, "AP242", "ap242_probe")
            text = path.read_text(encoding="latin-1")
            if "AP242_MANAGED_MODEL_BASED_3D_ENGINEERING" not in text:
                return False
            if "SI_UNIT(.MILLI.,.METRE.)" not in text:
                return False
            if text.count("MANIFOLD_SOLID_BREP") != 1:
                return False
            imported = require_one_solid(import_step(path))
            same_measure(solid, imported, "ap242 probe")
    except Exception:
        return False
    return True


@contextmanager
def _quiet_occt():
    messenger = Message.DefaultMessenger_s()
    previous = []
    for printer in list(messenger.Printers()):
        previous.append((printer, printer.GetTraceLevel()))
        printer.SetTraceLevel(Message_Gravity.Message_Fail)
    try:
        yield
    finally:
        for printer, level in previous:
            printer.SetTraceLevel(level)
