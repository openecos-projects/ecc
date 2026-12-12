"""Retain-backup support for in-place Workspace updates.

An in-place update atomically exchanges the Workspace directory with a
fully constructed staging tree; the staging path then holds the REPLACED
tree, which the update normally deletes. A retaining update instead renames
it to a hidden sibling ``.<name>.replace-backup-<N>`` (the lowest free N,
mirroring the Studio GUI's replacement-backup naming), keeping the replaced
generation — including its old Engineering Snapshot — next to the
Workspace.
"""

import logging
import os
import shutil
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)


def refresh_staging_siblings(target: Path, siblings: Iterable[Path] | None = None) -> list[Path]:
    prefix = f".{target.name}.staging-"
    return [
        sibling
        for sibling in (target.parent.iterdir() if siblings is None else siblings)
        if sibling.name.startswith(prefix) and (sibling.is_symlink() or sibling.is_dir())
    ]


def complete_refresh_exchange(replaced: Path, target: Path, *, retain_backup: bool) -> Path | None:
    """Dispose of or archive the old generation after the replacement is committed."""
    if not retain_backup:
        shutil.rmtree(replaced)
        return None
    backup = retain_replaced_tree(replaced, target)
    if backup is None:
        raise OSError(f"Could not archive the replaced Workspace at {replaced}")
    return backup


def retain_replaced_tree(staging: Path, target: Path) -> Path | None:
    """Rename the replaced tree at *staging* to a replace-backup sibling.

    This runs only after the update has committed, so a failure must not
    fail the update — and must not delete a tree the caller asked to retain
    either: a failed rename returns None and leaves the tree at *staging*
    (the caller skips its staging cleanup on our say-so), logged for
    diagnosis. Returns the backup directory on success.
    """
    backup = _free_backup_path(target)
    try:
        os.rename(staging, backup)
    except OSError as exc:
        logger.warning(
            "replaced Workspace tree left at staging path %s: backup rename to %s failed: %s",
            staging,
            backup,
            exc,
        )
        return None
    return backup


def _free_backup_path(target: Path) -> Path:
    number = 1
    while True:
        candidate = target.parent / f".{target.name}.replace-backup-{number}"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        number += 1
