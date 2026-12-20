"""Snapshot bounds, errors and compatibility exports for bounded reads."""

from chipcompiler.data.artifacts.read import (
    CHECKLIST_READ_MAX_BYTES,
    ENGINEERING_SNAPSHOT_MAX_BYTES,
)
from chipcompiler.utility.bounded_json import (
    BoundedJsonObject,
    BoundedJsonStatus,
    encoded_json_size,
    read_bounded_json_object,
)

__all__ = [
    "EngineeringSnapshotError",
    "SNAPSHOT_REBUILD_REQUIRED",
    "BoundedJsonObject",
    "BoundedJsonStatus",
    "CHECKLIST_READ_MAX_BYTES",
    "ENGINEERING_SNAPSHOT_MAX_BYTES",
    "encoded_json_size",
    "read_bounded_json_object",
]

SNAPSHOT_REBUILD_REQUIRED = "snapshot_rebuild_required"


class EngineeringSnapshotError(RuntimeError):
    def __init__(self, message: str, *, code: str = SNAPSHOT_REBUILD_REQUIRED):
        super().__init__(message)
        self.code = code
