"""Consistent project reads and compatibility exports for the import journal."""

import errno
import fcntl
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TypeVar

from chipcompiler.project.records.journal import (
    _BACKUP_NAME_RE,
    _CONFIG_FILENAME,
    _IMPORT_METADATA_FILES,
    _IMPORT_OWNED_SUBTREES,
    _JOURNAL_ENTRY_KEYS,
    _JOURNAL_TOP_KEYS,
    _MANIFEST_FILENAME,
    _RESERVED_ROOT_FILES,
    _SCRATCH_NAME_RE,
    _TIMING_TEMPLATE_FILENAME,
    IMPORT_JOURNAL_FILENAME,
    _inspection,
    _is_scratch_component,
    _lstat_in_dir,
    _open_and_read_in_dir,
    _open_rel_dir_nofollow,
    _parse_and_validate_journal,
    _require_recovery_allowed,
    _validated_backup_spec,
    _validated_raw_rel_path,
    journal_exists_in_dir,
    read_without_recovery,
    recover_incomplete_import_locked,
    remove_import_journal,
    validate_import_destination_rel,
    write_import_journal,
)
from chipcompiler.project.records.locking import MANIFEST_LOCK_FILENAME, is_project_lock_held
from chipcompiler.utility.file import PublishedEntry

__all__ = [
    "PublishedEntry",
    "IMPORT_JOURNAL_FILENAME",
    "MANIFEST_LOCK_FILENAME",
    "run_project_read_consistent",
    "read_project_file_consistent",
    "_BACKUP_NAME_RE",
    "_CONFIG_FILENAME",
    "_IMPORT_METADATA_FILES",
    "_IMPORT_OWNED_SUBTREES",
    "_JOURNAL_ENTRY_KEYS",
    "_JOURNAL_TOP_KEYS",
    "_MANIFEST_FILENAME",
    "_RESERVED_ROOT_FILES",
    "_SCRATCH_NAME_RE",
    "_TIMING_TEMPLATE_FILENAME",
    "_inspection",
    "_is_scratch_component",
    "_lstat_in_dir",
    "_open_and_read_in_dir",
    "_open_rel_dir_nofollow",
    "_parse_and_validate_journal",
    "_require_recovery_allowed",
    "_validated_backup_spec",
    "_validated_raw_rel_path",
    "journal_exists_in_dir",
    "read_without_recovery",
    "recover_incomplete_import_locked",
    "remove_import_journal",
    "validate_import_destination_rel",
    "write_import_journal",
]

_T = TypeVar("_T")


def run_project_read_consistent(
    project_dir: str | Path,
    reader: Callable[[int], _T],
    *,
    dir_fd: int | None = None,
    blocking: bool = True,
) -> _T:
    """Execute *reader(root_fd)* synchronized with import recovery and ``manifest_lock``.

    - If the current thread already holds ``manifest_lock`` for this directory,
      invokes *reader(root_fd)* directly without re-locking.
    - Otherwise takes a shared ``flock`` on ``.manifest.lock`` (opened read-only
      so read-only directories work) and runs *reader(root_fd)* inside it.
    - If an incomplete import journal is present, upgrades to exclusive
      ``manifest_lock`` (honoring *blocking*) to replay recovery once, then runs
      *reader(root_fd)* under that lock.
    - When ``.manifest.lock`` does not exist yet, runs a verified read-only pass
      checking that neither ``.manifest.lock`` nor the journal appeared during
      *reader(root_fd)*, retrying under lock if a writer started concurrently.
    """
    from chipcompiler.project.records.locking import manifest_lock

    owned_root_fd: int | None = None
    root_fd = dir_fd
    if root_fd is None:
        owned_root_fd = os.open(str(project_dir), os.O_RDONLY | os.O_DIRECTORY)
        root_fd = owned_root_fd
    try:
        root_st = os.fstat(root_fd)
        root_id = (root_st.st_dev, root_st.st_ino)
        if is_project_lock_held(root_id):
            return reader(root_fd)

        lock_flags = fcntl.LOCK_SH if blocking else (fcntl.LOCK_SH | fcntl.LOCK_NB)
        for _ in range(32):
            try:
                lock_fd: int | None = os.open(
                    MANIFEST_LOCK_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd
                )
            except FileNotFoundError:
                lock_fd = None

            if lock_fd is not None:
                needs_recovery = False
                retry = False
                try:
                    lock_st = os.fstat(lock_fd)
                    if stat.S_ISDIR(lock_st.st_mode):
                        if _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None:
                            raise IsADirectoryError(
                                errno.EISDIR,
                                "manifest lock path is a directory",
                                MANIFEST_LOCK_FILENAME,
                            )
                        result = reader(root_fd)
                        cur_lock = _lstat_in_dir(root_fd, MANIFEST_LOCK_FILENAME)
                        if (
                            cur_lock is not None
                            and stat.S_ISDIR(cur_lock.st_mode)
                            and (cur_lock.st_dev, cur_lock.st_ino)
                            == (lock_st.st_dev, lock_st.st_ino)
                            and _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is None
                        ):
                            return result
                        retry = True
                    else:
                        fcntl.flock(lock_fd, lock_flags)
                        try:
                            cur_lock = _lstat_in_dir(root_fd, MANIFEST_LOCK_FILENAME)
                            if cur_lock is None or (cur_lock.st_dev, cur_lock.st_ino) != (
                                lock_st.st_dev,
                                lock_st.st_ino,
                            ):
                                retry = True
                            elif _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None:
                                needs_recovery = True
                            else:
                                return reader(root_fd)
                        finally:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    with suppress(OSError):
                        os.close(lock_fd)

                if retry:
                    continue
                if needs_recovery:
                    _require_recovery_allowed()
                    with manifest_lock(project_dir, blocking=blocking, dir_fd=root_fd):
                        return reader(root_fd)
                continue

            if _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is not None:
                _require_recovery_allowed()
                with manifest_lock(project_dir, blocking=blocking, dir_fd=root_fd):
                    return reader(root_fd)

            result = reader(root_fd)
            if (
                _lstat_in_dir(root_fd, MANIFEST_LOCK_FILENAME) is None
                and _lstat_in_dir(root_fd, IMPORT_JOURNAL_FILENAME) is None
            ):
                return result
        raise OSError("concurrent manifest lock state changed repeatedly during read")
    finally:
        if owned_root_fd is not None:
            with suppress(OSError):
                os.close(owned_root_fd)


def read_project_file_consistent(
    project_dir: str | Path,
    filename: str,
    *,
    dir_fd: int | None = None,
    blocking: bool = True,
) -> bytes:
    """Read *filename* in *project_dir* synchronized with import recovery and locking."""
    return run_project_read_consistent(
        project_dir,
        lambda root_fd: _open_and_read_in_dir(root_fd, filename),
        dir_fd=dir_fd,
        blocking=blocking,
    )
