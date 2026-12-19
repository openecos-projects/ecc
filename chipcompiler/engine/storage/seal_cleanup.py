"""Ownership-bound cleanup for writer-isolated sealed assembly wrappers (R16-02 / R17-03).

Extracted from ``chipcompiler.engine.storage.seal`` to keep storage modules cohesive and < 700 L.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chipcompiler.engine.storage.seal import SealedAssembly


def _open_rel_parent_fd(
    root_fd: int,
    dir_parts: Sequence[str],
    expected_dir_inodes: Mapping[tuple[str, ...], tuple[int, int]] | None = None,
) -> int | None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(root_fd)
    prefix: tuple[str, ...] = ()
    try:
        for part in dir_parts:
            prefix = (*prefix, part)
            next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
            if expected_dir_inodes is not None:
                st = os.fstat(cur_fd)
                if expected_dir_inodes.get(prefix) != (st.st_dev, st.st_ino):
                    os.close(cur_fd)
                    return None
        return cur_fd
    except OSError:
        os.close(cur_fd)
        return None


def _chmod_owned_rel_dir(
    root_fd: int,
    parts: Sequence[str],
    expected_inode: tuple[int, int],
    mode: int,
    expected_dir_inodes: Mapping[tuple[str, ...], tuple[int, int]],
) -> None:
    dfd = _open_rel_parent_fd(root_fd, parts, expected_dir_inodes)
    if dfd is None:
        return
    try:
        st = os.fstat(dfd)
        if (st.st_dev, st.st_ino) == expected_inode:
            with suppress(OSError):
                os.fchmod(dfd, mode)
    finally:
        os.close(dfd)


def _unlink_owned_rel_file(
    root_fd: int,
    parts: Sequence[str],
    expected_inode: tuple[int, int],
    expected_dir_inodes: Mapping[tuple[str, ...], tuple[int, int]],
) -> None:
    pfd = _open_rel_parent_fd(root_fd, parts[:-1], expected_dir_inodes)
    if pfd is None:
        return
    try:
        leaf = parts[-1]
        st = os.lstat(leaf, dir_fd=pfd)
        if not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == expected_inode:
            os.unlink(leaf, dir_fd=pfd)
    except OSError:
        pass
    finally:
        os.close(pfd)


def _rmdir_owned_rel_dir(
    root_fd: int,
    parts: Sequence[str],
    expected_inode: tuple[int, int],
    expected_dir_inodes: Mapping[tuple[str, ...], tuple[int, int]],
) -> None:
    pfd = _open_rel_parent_fd(root_fd, parts[:-1], expected_dir_inodes)
    if pfd is None:
        return
    try:
        leaf = parts[-1]
        st = os.lstat(leaf, dir_fd=pfd)
        if not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == expected_inode:
            os.rmdir(leaf, dir_fd=pfd)
    except OSError:
        pass
    finally:
        os.close(pfd)


def cleanup_owned_assembly_contents(
    gen_fd: int,
    parent_name: str,
    parent_inode: tuple[int, int],
    attempt_id: str,
    attempt_inode: tuple[int, int] | None,
    created_files: Sequence[tuple[tuple[str, ...], tuple[int, int]]],
    created_dirs: Sequence[tuple[tuple[str, ...], tuple[int, int]]],
) -> None:
    """Remove ONLY positively identified owned files and directories inside ``parent_name``."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_inode_map = dict(created_dirs)
    try:
        pfd = os.open(parent_name, dir_flags, dir_fd=gen_fd)
    except OSError:
        return
    try:
        pst = os.fstat(pfd)
        if (pst.st_dev, pst.st_ino) != parent_inode:
            return
        if attempt_inode is not None:
            try:
                afd = os.open(attempt_id, dir_flags, dir_fd=pfd)
            except OSError:
                afd = -1
            if afd >= 0:
                try:
                    ast = os.fstat(afd)
                    if (ast.st_dev, ast.st_ino) == attempt_inode:
                        with suppress(OSError):
                            os.fchmod(afd, 0o700)
                        for d_parts, d_inode in created_dirs:
                            _chmod_owned_rel_dir(afd, d_parts, d_inode, 0o700, dir_inode_map)
                        for f_parts, f_inode in reversed(created_files):
                            _unlink_owned_rel_file(afd, f_parts, f_inode, dir_inode_map)
                        for d_parts, d_inode in reversed(created_dirs):
                            _rmdir_owned_rel_dir(afd, d_parts, d_inode, dir_inode_map)
                finally:
                    os.close(afd)
                with suppress(OSError):
                    ast_now = os.lstat(attempt_id, dir_fd=pfd)
                    if (
                        not stat.S_ISLNK(ast_now.st_mode)
                        and (ast_now.st_dev, ast_now.st_ino) == attempt_inode
                    ):
                        os.rmdir(attempt_id, dir_fd=pfd)
    finally:
        os.close(pfd)
    with suppress(OSError):
        pst_now = os.lstat(parent_name, dir_fd=gen_fd)
        if not stat.S_ISLNK(pst_now.st_mode) and (pst_now.st_dev, pst_now.st_ino) == parent_inode:
            os.rmdir(parent_name, dir_fd=gen_fd)


def cleanup_sealed_assembly(
    gen_fd: int,
    assembly: SealedAssembly,
    *,
    published: bool,
) -> bool:
    """Clean up owned assembly wrapper safely (R16-02 / R17-03).

    When *published* is True, fails closed (returns False) if wrapper identity changed,
    ``os.listdir`` fails or sees foreign entries, or non-recursive ``os.rmdir`` fails.
    """
    clean = True
    if published:
        try:
            pst = os.fstat(assembly.parent_fd)
            if (pst.st_dev, pst.st_ino) != assembly.parent_inode or os.listdir(assembly.parent_fd):
                clean = False
        except OSError:
            clean = False
    with suppress(OSError):
        os.close(assembly.attempt_fd)
    with suppress(OSError):
        os.close(assembly.parent_fd)
    if published:
        if not clean:
            return False
        try:
            pst_now = os.lstat(assembly.parent_name, dir_fd=gen_fd)
            if (
                stat.S_ISLNK(pst_now.st_mode)
                or (pst_now.st_dev, pst_now.st_ino) != assembly.parent_inode
            ):
                return False
            os.rmdir(assembly.parent_name, dir_fd=gen_fd)
        except OSError:
            return False
        return True
    cleanup_owned_assembly_contents(
        gen_fd,
        assembly.parent_name,
        assembly.parent_inode,
        assembly.attempt_id,
        assembly.attempt_id_inode,
        assembly.created_files,
        assembly.created_dirs,
    )
    return True
