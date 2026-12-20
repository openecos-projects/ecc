"""Compatibility alias for ``chipcompiler.storage.generation.staging``."""

import sys

from chipcompiler.storage.generation import staging as _canonical
from chipcompiler.storage.generation.staging import (
    copy_file_to_staging_nofollow,
    os,
    serialize_canonical_json,
    uuid,
    write_json_in_dir_fd,
    write_staged_bytes_nofollow,
)

__all__ = [
    "copy_file_to_staging_nofollow",
    "os",
    "serialize_canonical_json",
    "uuid",
    "write_json_in_dir_fd",
    "write_staged_bytes_nofollow",
]

sys.modules[__name__] = _canonical
