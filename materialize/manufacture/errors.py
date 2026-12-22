"""Failures while building a machining bundle."""

from materialize.errors import CommandError


class ManufactureError(CommandError):
    """The part or its process spec cannot be exported.

    Sanity-check findings are not this error. Those are warnings on the bundle.
    """
