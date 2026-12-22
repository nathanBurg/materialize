"""Per-commit CAD snapshots of a hardware git repository.

Bytes come from git objects. New snapshots are keyed by the full commit
sha. The upload never deletes a remote object.
"""

from materialize.snapshot.service import snapshot_commits

__all__ = ["snapshot_commits"]
