"""Machining export for a finished build123d part.

Phase 1 writes a STEP solid or a DXF plate profile, plus a manifest, and
can store that bundle with the same versioned uploader as the print files.
It does not call a shop or place an order.
"""

from materialize.manufacture.bundle import Bundle, export_bundle, run_manufacture, store_bundle
from materialize.manufacture.errors import ManufactureError
from materialize.manufacture.manifest import SCHEMA_VERSION, validate_manifest
from materialize.manufacture.rules import load_rules
from materialize.manufacture.spec import ProcessSpec, ThreadSpec, spec_from_module
from materialize.manufacture.step_export import ap242_supported

__all__ = [
    "SCHEMA_VERSION",
    "Bundle",
    "ManufactureError",
    "ProcessSpec",
    "ThreadSpec",
    "ap242_supported",
    "export_bundle",
    "load_rules",
    "run_manufacture",
    "spec_from_module",
    "store_bundle",
    "validate_manifest",
]
