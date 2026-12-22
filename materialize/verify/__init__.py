"""Local functional checks for parts that must move, flex, clamp, or snap."""

from materialize.verify.run import verify_module
from materialize.verify.spec import FunctionSpec

__all__ = ["FunctionSpec", "verify_module"]
