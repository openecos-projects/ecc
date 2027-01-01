"""Zero-copy CoW (FICLONE) and atomic hardlink live projection for generation artifacts."""

import errno
import hashlib
import os
import stat
import uuid
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Protocol

from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.paths import open_dir_nofollow, validate_single_component
from chipcompiler.utility.permissions import ensure_user_rw_mode

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

PROJECTABLE_DIRS: tuple[str, ...] = ("output", "report", "feature", "analysis")
PROJECTABLE_PREFIXES: tuple[str, ...] = tuple(f"{name}/" for name in PROJECTABLE_DIRS)
# Rewritable metadata/control files (matching engine/workspace/clone.py) stay independent
# on non-CoW hardlink fallback so post-commit in-place refreshes cannot mutate sealed generations.
_HARDLINK_EXCLUDED_SUFFIXES: frozenset[str] = frozenset({".json", ".tcl", ".toml"})

_FICLONE = 0x40049409
_FICLONE_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EOPNOTSUPP,
        errno.EINVAL,
        errno.EXDEV,
        errno.ENOTTY,
        errno.EPERM,
        errno.ENOSYS,
        errno.EBADF,
        errno.EISDIR,
        errno.EACCES,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
    }
)


class _ArtifactEntryLike(Protocol):
    @property
    def relative_path(self) -> str: ...
    @property
    def sha256(self) -> str: ...
    @property
    def size_bytes(self) -> int: ...
    @property
    def dev(self) -> int | None: ...
    @property
    def ino(self) -> int | None: ...


class _ManifestLike(Protocol):
    @property
    def files(self) -> Sequence[_ArtifactEntryLike]: ...


def is_projectable_relpath(relative_path: str) -> bool:
    """Return True for payload paths eligible for zero-copy live projection."""
    return relative_path.startswith(PROJECTABLE_PREFIXES)


def is_hardlink_projectable_relpath(relative_path: str) -> bool:
    """Return True for payload paths safe to share via non-CoW hardlinks."""
    return (
        is_projectable_relpath(relative_path)
        and Path(relative_path).suffix.lower() not in _HARDLINK_EXCLUDED_SUFFIXES
    )


def _split_projectable_relpath(relative_path: str) -> tuple[str, ...] | None:
    if not relative_path or relative_path.startswith("/") or "\\" in relative_path:
        return None
    parts = tuple(relative_path.split("/"))
    if len(parts) < 2 or parts[0] not in PROJECTABLE_DIRS:
        return None
    for part in parts:
        if not part or part in {".", ".."}:
            return None
        validate_single_component(part, label="artifact path component")
    return parts


def try_ficlone(src_fd: int, dst_fd: int) -> bool:
    """Clone file data extents via Linux ``FICLONE`` ioctl; return False when unsupported."""
    if fcntl is None or not hasattr(fcntl, "ioctl"):
        return False
    try:
        fcntl.ioctl(dst_fd, _FICLONE, src_fd)
        return True
    except OSError as exc:
        if exc.errno in _FICLONE_UNSUPPORTED_ERRNOS:
            return False
        raise


def _projection_temp_name(leaf: str) -> str:
    suffix = f".ecc-proj.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    candidate = f".{leaf}{suffix}"
    if len(candidate.encode("utf-8")) <= 255:
        return candidate
    return f".ecc-proj.{os.getpid()}.{uuid.uuid4().hex[:12]}"


def _verify_live_matches_entry(
    live_parent_fd: int,
    leaf: str,
    *,
    gen_inode: tuple[int, int],
    expected_sha256: str,
    expected_size: int,
) -> os.stat_result | None:
    """Confirm *leaf* is an unprojected regular file matching *expected_sha256*."""
    fd = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=live_parent_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            return None
        if (before.st_dev, before.st_ino) == gen_inode or before.st_size != expected_size:
            return None
        hasher = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > expected_size:
                return None
            hasher.update(chunk)
        after = os.fstat(fd)
        if (
            total != expected_size
            or hasher.hexdigest() != expected_sha256
            or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
            or after.st_size != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_ctime_ns != before.st_ctime_ns
        ):
            return None
        return after
    finally:
        os.close(fd)


def _live_identity_unchanged(
    live_parent_fd: int,
    leaf: str,
    expected: os.stat_result,
) -> bool:
    cur = os.lstat(leaf, dir_fd=live_parent_fd)
    return (
        not stat.S_ISLNK(cur.st_mode)
        and stat.S_ISREG(cur.st_mode)
        and (cur.st_dev, cur.st_ino) == (expected.st_dev, expected.st_ino)
        and cur.st_size == expected.st_size
        and cur.st_mtime_ns == expected.st_mtime_ns
        and cur.st_ctime_ns == expected.st_ctime_ns
    )


def _unlink_owned_temp(parent_fd: int, tmp_name: str, expected_inode: tuple[int, int]) -> None:
    with suppress(OSError):
        st = os.lstat(tmp_name, dir_fd=parent_fd)
        if (
            not stat.S_ISLNK(st.st_mode)
            and stat.S_ISREG(st.st_mode)
            and (st.st_dev, st.st_ino) == expected_inode
        ):
            os.unlink(tmp_name, dir_fd=parent_fd)


def _project_single_entry(
    step_dir: Path,
    generation_dir: Path,
    *,
    parts: tuple[str, ...],
    allow_hardlink: bool,
    sha256: str,
    size_bytes: int,
    expected_dev: int | None,
    expected_ino: int | None,
) -> bool:
    parent_parts = parts[:-1]
    leaf = parts[-1]
    gen_parent_fd = -1
    live_parent_fd = -1
    gen_fd = -1
    try:
        gen_parent_fd = open_dir_nofollow(generation_dir, parent_parts, create=False)
        live_parent_fd = open_dir_nofollow(step_dir, parent_parts, create=False)
        gen_fd = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=gen_parent_fd)
        gen_st = os.fstat(gen_fd)
        if not stat.S_ISREG(gen_st.st_mode) or gen_st.st_size != size_bytes:
            return False
        gen_inode = (gen_st.st_dev, gen_st.st_ino)
        if (
            expected_dev is not None
            and expected_ino is not None
            and gen_inode != (expected_dev, expected_ino)
        ):
            return False

        live_st = _verify_live_matches_entry(
            live_parent_fd,
            leaf,
            gen_inode=gen_inode,
            expected_sha256=sha256,
            expected_size=size_bytes,
        )
        if live_st is None:
            return False

        tmp_name = _projection_temp_name(leaf)
        tmp_inode: tuple[int, int] | None = None
        try:
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=live_parent_fd,
            )
            try:
                tmp_fstat = os.fstat(tmp_fd)
                tmp_inode = (tmp_fstat.st_dev, tmp_fstat.st_ino)
                cloned = try_ficlone(gen_fd, tmp_fd)
                if cloned:
                    os.fchmod(tmp_fd, stat.S_IMODE(gen_st.st_mode))
                    os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)

            if not cloned:
                _unlink_owned_temp(live_parent_fd, tmp_name, tmp_inode)
                tmp_inode = None
                if not allow_hardlink:
                    return False
                os.link(
                    leaf,
                    tmp_name,
                    src_dir_fd=gen_parent_fd,
                    dst_dir_fd=live_parent_fd,
                    follow_symlinks=False,
                )
                tmp_inode = gen_inode

            tmp_st = os.lstat(tmp_name, dir_fd=live_parent_fd)
            if (
                stat.S_ISLNK(tmp_st.st_mode)
                or not stat.S_ISREG(tmp_st.st_mode)
                or (tmp_st.st_dev, tmp_st.st_ino) != tmp_inode
            ):
                return False
            if not _live_identity_unchanged(live_parent_fd, leaf, live_st):
                return False

            os.replace(tmp_name, leaf, src_dir_fd=live_parent_fd, dst_dir_fd=live_parent_fd)
            tmp_inode = None
            return True
        finally:
            if tmp_inode is not None:
                _unlink_owned_temp(live_parent_fd, tmp_name, tmp_inode)
    finally:
        if gen_fd >= 0:
            os.close(gen_fd)
        if live_parent_fd >= 0:
            os.close(live_parent_fd)
        if gen_parent_fd >= 0:
            os.close(gen_parent_fd)


def project_generation_to_live(
    step_dir: Path,
    generation_dir: Path,
    manifest: _ManifestLike,
) -> int:
    """Replace live payload files with zero-copy CoW clones or atomic hardlinks to *generation_dir*.

    Only ``output/``, ``report/``, ``feature/``, and ``analysis/`` payload files whose content
    still matches the sealed manifest digest are projected; root metadata files remain independent
    ``nlink == 1`` inodes. On non-CoW filesystems where hardlink fallback is used, rewritable
    metadata files (``.json``, ``.tcl``, ``.toml``) also remain independent inodes. Best-effort
    per file so exotic filesystems never fail a commit.
    """
    projected = 0
    for entry in manifest.files:
        try:
            parts = _split_projectable_relpath(entry.relative_path)
            if parts is None:
                continue
            allow_hardlink = Path(parts[-1]).suffix.lower() not in _HARDLINK_EXCLUDED_SUFFIXES
            if _project_single_entry(
                step_dir,
                generation_dir,
                parts=parts,
                allow_hardlink=allow_hardlink,
                sha256=entry.sha256,
                size_bytes=entry.size_bytes,
                expected_dev=entry.dev,
                expected_ino=entry.ino,
            ):
                projected += 1
        except (OSError, WorkspaceError):
            continue
    return projected


def unlink_shared_live_artifacts(step_dir: Path) -> int:
    """Unlink any hardlinked (``st_nlink > 1``) live payload files before a step rerun.

    Walks only ``output/``, ``report/``, ``feature/``, and ``analysis/`` strictly via
    ``O_NOFOLLOW`` directory descriptors; ignores missing or symlinked directories, never touches
    ``.generations/``, ``.staging/``, or ``.quarantine/``, and propagates genuine traversal
    errors (such as ``EACCES``/``EIO``) so unreadable directories cannot hide writable hardlinks.
    """
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    unlinked = 0

    def _walk(dir_fd: int) -> None:
        nonlocal unlinked
        st_dir = os.fstat(dir_fd)
        if (st_dir.st_mode & stat.S_IWUSR) == 0:
            os.fchmod(dir_fd, ensure_user_rw_mode(st_dir.st_mode, is_dir=True))
        for name in os.listdir(dir_fd):
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        continue
                    raise
                try:
                    _walk(child_fd)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=dir_fd)
                    unlinked += 1

    for sub in PROJECTABLE_DIRS:
        try:
            sub_fd = open_dir_nofollow(step_dir, (sub,), create=False)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except WorkspaceError as exc:
            if exc.code in {"artifact.symlink_forbidden", "artifact.unsupported_file_type"}:
                continue
            raise
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                continue
            raise
        try:
            _walk(sub_fd)
        finally:
            os.close(sub_fd)
    return unlinked
