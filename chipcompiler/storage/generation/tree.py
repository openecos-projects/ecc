"""Descriptor-relative snapshots and ownership-checked tree removal."""

import os
import stat
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from contextlib import suppress
from pathlib import Path
from typing import Literal

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.paths import (
    _raise_dir_open_error,
    open_dir_nofollow,
    validate_single_component,
    verify_dir_fd_identity,
)


def snapshot_tree_inodes(
    parent_fd: int,
    name: str,
    *,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Snapshot ``rel_path -> (st_dev, st_ino)`` for dir *name* under *parent_fd* (R14-F01)."""

    safe_name = validate_single_component(
        name, label="directory entry", error_cls=error_cls, category="auth_security"
    )
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    snapshot: dict[tuple[str, ...], tuple[int, int]] = {}

    def _walk(dir_fd: int, prefix: tuple[str, ...]) -> None:
        for child_name in os.listdir(dir_fd):
            try:
                st = os.lstat(child_name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            rel = (*prefix, child_name)
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                try:
                    child_fd = os.open(child_name, dir_flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                try:
                    cst = os.fstat(child_fd)
                    snapshot[rel] = (cst.st_dev, cst.st_ino)
                    _walk(child_fd, rel)
                finally:
                    os.close(child_fd)
            else:
                snapshot[rel] = (st.st_dev, st.st_ino)

    root_fd = os.open(safe_name, dir_flags, dir_fd=parent_fd)
    try:
        rst = os.fstat(root_fd)
        snapshot[()] = (rst.st_dev, rst.st_ino)
        _walk(root_fd, ())
    finally:
        os.close(root_fd)
    return snapshot


def rmtree_in_dir_fd(
    parent_fd: int,
    name: str,
    *,
    expected_parent_path: Path | None = None,
    expected_target_id: tuple[int, int] | None = None,
    expected_subtree_ids: Mapping[tuple[str, ...], tuple[int, int]] | None = None,
    forbidden_dir_ids: AbstractSet[tuple[int, int]] = frozenset(),
    forbidden_ids: AbstractSet[tuple[int, int]] = frozenset(),
    reject_shared_files: bool = False,
    shared_allowed_top_dirs: AbstractSet[str] = frozenset(),
    reject_shared_names: AbstractSet[str] = frozenset(),
    allow_chmod_readonly: bool = False,
    missing_ok: bool = False,
    error_cls: type[WorkspaceError] = WorkspaceError,
) -> None:
    """Recursively delete directory *name* strictly inside *parent_fd* without following symlinks
    or re-resolving pathnames (R12-02 / R13-01 / R14-F01 / R15-01).
    """
    all_forbidden_ids = forbidden_dir_ids | forbidden_ids
    safe_name = validate_single_component(
        name,
        label="directory entry",
        error_cls=error_cls,
        category="auth_security",
    )
    if expected_parent_path is not None:
        verify_dir_fd_identity(parent_fd, expected_parent_path, error_cls=error_cls)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def _clear_dir_fd(dir_fd: int, prefix: tuple[str, ...]) -> None:
        for child_name in os.listdir(dir_fd):
            rel = (*prefix, child_name)
            try:
                st = os.lstat(child_name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                try:
                    child_fd = os.open(child_name, dir_flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    _raise_dir_open_error(
                        exc,
                        child_name,
                        path_for_lstat=child_name,
                        dir_fd=dir_fd,
                        error_cls=error_cls,
                        category="auth_security",
                    )
                try:
                    cst = os.fstat(child_fd)
                    cid = (cst.st_dev, cst.st_ino)
                    if cid in all_forbidden_ids or (
                        expected_subtree_ids is not None and expected_subtree_ids.get(rel) != cid
                    ):
                        raise error_cls(
                            "workspace.revision_conflict",
                            f"Subdirectory '{'/'.join(rel)}' identity changed before deletion.",
                            category="concurrency",
                        )
                    if allow_chmod_readonly and (cst.st_mode & 0o200) == 0:
                        os.fchmod(child_fd, 0o700)
                    _clear_dir_fd(child_fd, rel)
                finally:
                    os.close(child_fd)
                try:
                    cur_c = os.lstat(child_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(cur_c.st_mode) or (cur_c.st_dev, cur_c.st_ino) != cid:
                    raise error_cls(
                        "workspace.revision_conflict",
                        f"Subdirectory '{'/'.join(rel)}' identity changed before rmdir.",
                        category="concurrency",
                    )
                with suppress(FileNotFoundError):
                    os.rmdir(child_name, dir_fd=dir_fd)
            else:
                fid = (st.st_dev, st.st_ino)
                shared = stat.S_ISREG(st.st_mode) and st.st_nlink > 1
                shared_forbidden = shared and (
                    (reject_shared_files and (not rel or rel[0] not in shared_allowed_top_dirs))
                    or (len(rel) == 1 and rel[0] in reject_shared_names)
                )
                if (
                    fid in all_forbidden_ids
                    or (expected_subtree_ids is not None and expected_subtree_ids.get(rel) != fid)
                    or shared_forbidden
                ):
                    raise error_cls(
                        "workspace.revision_conflict",
                        f"Entry '{'/'.join(rel)}' identity changed before unlink.",
                        category="concurrency",
                    )
                with suppress(FileNotFoundError):
                    os.unlink(child_name, dir_fd=dir_fd)

    try:
        target_fd = os.open(safe_name, dir_flags, dir_fd=parent_fd)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    except OSError as exc:
        _raise_dir_open_error(
            exc,
            safe_name,
            path_for_lstat=safe_name,
            dir_fd=parent_fd,
            error_cls=error_cls,
            category="auth_security",
        )
    try:
        if expected_parent_path is not None:
            verify_dir_fd_identity(parent_fd, expected_parent_path, error_cls=error_cls)
        t_st = os.fstat(target_fd)
        tid = (t_st.st_dev, t_st.st_ino)
        if tid in all_forbidden_ids or (
            expected_target_id is not None and tid != expected_target_id
        ):
            raise error_cls(
                "workspace.revision_conflict",
                f"Target directory '{safe_name}' identity changed before deletion.",
                category="concurrency",
            )
        if allow_chmod_readonly and (t_st.st_mode & 0o200) == 0:
            os.fchmod(target_fd, 0o700)
        _clear_dir_fd(target_fd, ())
    finally:
        os.close(target_fd)
    if expected_parent_path is not None:
        verify_dir_fd_identity(parent_fd, expected_parent_path, error_cls=error_cls)
    if expected_target_id is not None:
        try:
            cur_t_st = os.lstat(safe_name, dir_fd=parent_fd)
        except FileNotFoundError as exc:
            if missing_ok:
                return
            raise error_cls(
                "workspace.revision_conflict",
                f"Target directory '{safe_name}' vanished before rmdir.",
                category="concurrency",
            ) from exc
        if stat.S_ISLNK(cur_t_st.st_mode) or (cur_t_st.st_dev, cur_t_st.st_ino) != (
            expected_target_id
        ):
            raise error_cls(
                "workspace.revision_conflict",
                f"Target directory '{safe_name}' identity changed before rmdir.",
                category="concurrency",
            )
    try:
        os.rmdir(safe_name, dir_fd=parent_fd)
    except FileNotFoundError:
        if not missing_ok:
            raise


def remove_workspace_tree(root: Path, *, ignore_errors: bool = False) -> None:
    """Remove a discarded workspace or artifact tree without following links.

    Only directory descriptors may be made writable. File inodes may still
    belong to a live workspace after a hardlinked fork.
    """
    try:
        parent_fd = open_dir_nofollow(root.parent)
        try:
            target = os.lstat(root.name, dir_fd=parent_fd)
            rmtree_in_dir_fd(
                parent_fd,
                root.name,
                expected_parent_path=root.parent,
                expected_target_id=(target.st_dev, target.st_ino),
                allow_chmod_readonly=True,
                missing_ok=True,
            )
        finally:
            os.close(parent_fd)
    except FileNotFoundError:
        return
    except (OSError, WorkspaceError):
        if not ignore_errors:
            raise
