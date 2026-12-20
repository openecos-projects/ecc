"""Validate directory components stored in flow step records."""

from collections.abc import Mapping
from pathlib import PurePath


def is_step_directory_name(name: str) -> bool:
    """Whether *name* is a single directory name directly under the workspace."""
    return bool(name) and name not in {".", ".."} and PurePath(name).name == name


def recorded_step_directory(record: Mapping[str, object]) -> str:
    """The directory name a flow ledger step records.

    Every current ledger step must record its directory. A missing directory
    or a name that is not a single path component raises ``ValueError``.
    """
    directory = record.get("directory")
    if directory is None:
        raise ValueError(
            f"flow step {record.get('name', '<unnamed>')} has no recorded directory; "
            "create a new workspace"
        )
    if not isinstance(directory, str) or not is_step_directory_name(directory):
        raise ValueError(f"flow step directory must be a single directory name: {directory!r}")
    return directory
