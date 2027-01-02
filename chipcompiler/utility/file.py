#!/usr/bin/env python

import errno
import hashlib
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility.permissions import (
    default_dir_mode as default_dir_mode,
)
from chipcompiler.utility.permissions import (
    default_file_mode as default_file_mode,
)
from chipcompiler.utility.permissions import (
    ensure_path_user_rw as ensure_path_user_rw,
)
from chipcompiler.utility.permissions import (
    ensure_user_rw_mode as ensure_user_rw_mode,
)


class PostReplaceFsyncError(OSError):
    """Raised when ``os.replace`` succeeded but parent-directory ``fsync`` failed (R15-06)."""


def write_bytes_atomic(path: str | Path, data: bytes) -> None:
    """Replace the file at `path` with `data` via a sibling temp file + os.replace."""
    directory = os.path.dirname(os.path.abspath(path))
    try:
        mode = ensure_user_rw_mode(os.stat(path).st_mode)
    except OSError:
        mode = default_file_mode()
    fd, tmp_path = tempfile.mkstemp(
        dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        os.unlink(tmp_path)
        raise
    # R14-F09 / R15-06: Durably fsync parent directory after atomic rename; signal post-replace
    # durability failure explicitly via PostReplaceFsyncError so callers reconcile projections.
    try:
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        raise PostReplaceFsyncError(exc.errno, exc.strerror or str(exc), str(path)) from exc


def write_text_atomic(path: str | Path, text: str) -> None:
    """Replace the file at `path` with `text` via a sibling temp file + os.replace.

    A plain `open(path, "w")` truncates first, so an interruption or write
    failure after truncation can destroy the existing file; the sibling temp
    file keeps the old content intact until the fully written replacement
    can be renamed in. An existing file's permissions are preserved
    (mkstemp's 0600 would otherwise silently narrow a shared ecc.toml); a
    new file gets the umask-respecting default the plain write would have
    produced.
    """
    write_bytes_atomic(path, text.encode("utf-8"))


def read_text_and_mode(path: str | Path) -> tuple[str, int]:
    """Read UTF-8 text and permission bits from one open file descriptor."""
    fd = os.open(str(path), os.O_RDONLY)
    with os.fdopen(fd, "rb") as handle:
        mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
        data = handle.read()
    return data.decode("utf-8"), mode


def fd_is_within_root(dir_fd: int, root_id: tuple[int, int]) -> bool:
    """Return True iff the open directory *dir_fd* sits at or beneath inode *root_id*."""
    st = os.fstat(dir_fd)
    cur_id = (st.st_dev, st.st_ino)
    if cur_id == root_id:
        return True
    walk_fd: int | None = None
    try:
        while True:
            parent_fd = os.open(
                "..",
                os.O_RDONLY | os.O_DIRECTORY,
                dir_fd=dir_fd if walk_fd is None else walk_fd,
            )
            if walk_fd is not None:
                os.close(walk_fd)
            walk_fd = parent_fd
            parent_st = os.fstat(walk_fd)
            parent_id = (parent_st.st_dev, parent_st.st_ino)
            if parent_id == root_id:
                return True
            if parent_id == cur_id:
                return False
            cur_id = parent_id
    finally:
        if walk_fd is not None:
            with suppress(OSError):
                os.close(walk_fd)


def chmod_folder(folder: str, mode: int = 0o777):
    def _try_chmod(path):
        with suppress(Exception):
            os.chmod(path, mode)

    for root, dirs, files in os.walk(folder):
        _try_chmod(root)
        for file in files:
            _try_chmod(os.path.join(root, file))
        for dir in dirs:
            full_path = os.path.join(root, dir)
            _try_chmod(full_path)


@dataclass(frozen=True)
class PublishedEntry:
    """One journaled file replacement pinned to an open parent directory descriptor."""

    parent_fd: int
    leaf_name: str
    dest: Path
    backup_name: str | None


def _open_unique_temp_in_dir(parent_fd: int, prefix: str) -> tuple[int, str]:
    """Create a new sibling file inside *parent_fd* without following symlinks."""
    for _ in range(128):
        name = f"{prefix}{uuid.uuid4().hex}"
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
            return fd, name
        except FileExistsError:
            continue
    raise OSError(f"unable to allocate unique temp file with prefix {prefix!r}")


def _copy_fd_contents(src_path: Path, dst_fd: int, *, mode: int, st: os.stat_result) -> None:
    """Stream *src_path* into *dst_fd*, applying mode, timestamps, and fsync."""
    with os.fdopen(dst_fd, "wb") as dst_handle:
        with src_path.open("rb") as src_handle:
            shutil.copyfileobj(src_handle, dst_handle)
        dst_handle.flush()
        os.fchmod(dst_handle.fileno(), mode)
        with suppress(OSError):
            os.utime(dst_handle.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))
        os.fsync(dst_handle.fileno())


def _create_rollback_backup_in_dir(
    parent_fd: int, leaf_name: str, existing_st: os.stat_result
) -> str:
    """Create a sibling rollback backup of *leaf_name* strictly inside *parent_fd*."""
    candidate = f".ecc-bak-{uuid.uuid4().hex}"
    if stat.S_ISLNK(existing_st.st_mode):
        target = os.readlink(leaf_name, dir_fd=parent_fd)
        os.symlink(target, candidate, dir_fd=parent_fd)
        return candidate
    try:
        os.link(leaf_name, candidate, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except OSError:
        pass
    else:
        try:
            bak_fd = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                os.fsync(bak_fd)
            finally:
                os.close(bak_fd)
        except BaseException:
            with suppress(OSError):
                os.unlink(candidate, dir_fd=parent_fd)
            raise
        return candidate
    dst_fd, fallback_name = _open_unique_temp_in_dir(parent_fd, ".ecc-bak-")
    try:
        with os.fdopen(dst_fd, "wb") as dst_handle:
            src_fd = os.open(leaf_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
            with os.fdopen(src_fd, "rb") as src_handle:
                shutil.copyfileobj(src_handle, dst_handle)
            dst_handle.flush()
            os.fchmod(dst_handle.fileno(), stat.S_IMODE(existing_st.st_mode))
            with suppress(OSError):
                os.utime(
                    dst_handle.fileno(),
                    ns=(existing_st.st_atime_ns, existing_st.st_mtime_ns),
                )
            os.fsync(dst_handle.fileno())
    except BaseException:
        with suppress(OSError):
            os.unlink(fallback_name, dir_fd=parent_fd)
        raise
    return fallback_name


class PinnedDirectoryCache:
    """Open and pin validated directories by file descriptor for TOCTOU-safe publishing."""

    def __init__(
        self,
        root: Path,
        *,
        anchor: Path | None = None,
        pinned_dirs: Mapping[Path, tuple[int, int]] | None = None,
        allowed_symlink_dirs: Iterable[Path] = (),
    ) -> None:
        self._root = Path(os.path.abspath(root))
        self._anchor = Path(os.path.abspath(anchor)) if anchor is not None else None
        self._pinned_dirs: dict[Path, tuple[int, int]] = {
            Path(os.path.abspath(path)): dev_ino for path, dev_ino in (pinned_dirs or {}).items()
        }
        self._allowed_symlinks: set[Path] = {
            Path(os.path.abspath(path)) for path in allowed_symlink_dirs
        }
        self._fds: dict[Path, int] = {}
        self._owned_fds: list[int] = []
        self._anchor_id: tuple[int, int] | None = None
        self._root_id: tuple[int, int] | None = None
        self.created_dirs: list[tuple[int, str]] = []
        self.created_rel_dirs: list[str] = []

    def __enter__(self) -> "PinnedDirectoryCache":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()

    def close(self) -> None:
        for fd in reversed(self._owned_fds):
            with suppress(OSError):
                os.close(fd)
        self._owned_fds.clear()
        self._fds.clear()

    def _verify_pinned(self, fd: int, full_path: Path) -> None:
        expected = self._pinned_dirs.get(full_path)
        if expected is not None:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != expected:
                raise OSError(f"validated directory changed before publication: {full_path}")

    def _open_component(
        self,
        parent_fd: int | None,
        name: str,
        full_path: Path,
        *,
        create: bool,
        contain_id: tuple[int, int] | None = None,
    ) -> int:
        flags = os.O_RDONLY | os.O_DIRECTORY
        is_allowed_symlink = full_path in self._allowed_symlinks
        if not is_allowed_symlink:
            flags |= os.O_NOFOLLOW
        try:
            fd = (
                os.open(name, flags)
                if parent_fd is None
                else os.open(name, flags, dir_fd=parent_fd)
            )
        except FileNotFoundError:
            if not create:
                raise
            if full_path in self._pinned_dirs:
                raise OSError(
                    f"validated directory vanished before publication: {full_path}"
                ) from None
            if parent_fd is None:
                os.mkdir(name)
            else:
                os.mkdir(name, dir_fd=parent_fd)
                self.created_dirs.append((parent_fd, name))
                if full_path != self._root and full_path.is_relative_to(self._root):
                    self.created_rel_dirs.append(str(full_path.relative_to(self._root)))
            open_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = (
                os.open(name, open_flags)
                if parent_fd is None
                else os.open(name, open_flags, dir_fd=parent_fd)
            )
        try:
            self._verify_pinned(fd, full_path)
            if (
                is_allowed_symlink
                and contain_id is not None
                and not fd_is_within_root(fd, contain_id)
            ):
                raise OSError(
                    f"validated symlink target moved outside containment root: {full_path}"
                )
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        self._owned_fds.append(fd)
        return fd

    def _open_pinned_anchor(self, anchor: Path) -> int:
        fd = os.open(str(anchor), os.O_RDONLY | os.O_DIRECTORY)
        try:
            self._verify_pinned(fd, anchor)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        self._owned_fds.append(fd)
        return fd

    def ensure_root(self) -> int:
        cached = self._fds.get(self._root)
        if cached is not None:
            return cached
        if self._anchor is not None and self._root.is_relative_to(self._anchor):
            cur_fd = self._open_pinned_anchor(self._anchor)
            anchor_st = os.fstat(cur_fd)
            self._anchor_id = (anchor_st.st_dev, anchor_st.st_ino)
            cur_path = self._anchor
            self._fds[cur_path] = cur_fd
            for part in self._root.relative_to(self._anchor).parts:
                cur_path = cur_path / part
                cur_fd = self._open_component(
                    cur_fd, part, cur_path, create=True, contain_id=self._anchor_id
                )
                self._fds[cur_path] = cur_fd
            self._fds[self._root] = cur_fd
            root_st = os.fstat(cur_fd)
            self._root_id = (root_st.st_dev, root_st.st_ino)
            return cur_fd
        if self._root.exists() or self._root.is_symlink():
            fd = self._open_component(None, str(self._root), self._root, create=False)
            self._fds[self._root] = fd
            root_st = os.fstat(fd)
            self._root_id = (root_st.st_dev, root_st.st_ino)
            return fd
        cursor = self._root
        while not cursor.exists() and cursor.parent != cursor:
            cursor = cursor.parent
        cur_fd = self._open_pinned_anchor(cursor)
        anchor_st = os.fstat(cur_fd)
        self._anchor_id = (anchor_st.st_dev, anchor_st.st_ino)
        cur_path = cursor
        for part in self._root.relative_to(cursor).parts:
            cur_path = cur_path / part
            cur_fd = self._open_component(
                cur_fd, part, cur_path, create=True, contain_id=self._anchor_id
            )
            self._fds[cur_path] = cur_fd
        self._fds[self._root] = cur_fd
        root_st = os.fstat(cur_fd)
        self._root_id = (root_st.st_dev, root_st.st_ino)
        return cur_fd

    def _verify_cached_dir(self, fd: int, path: Path) -> None:
        """Revalidate that *path* still resolves from the pinned root to *fd*'s inode."""
        if path == self._root or self._root_id is None:
            return
        root_fd = self._fds.get(self._root)
        if root_fd is None or not path.is_relative_to(self._root):
            raise OSError(f"cached publish directory moved outside root: {path}")
        cached_st = os.fstat(fd)
        cached_id = (cached_st.st_dev, cached_st.st_ino)
        cur_fd = root_fd
        cur_path = self._root
        try:
            for part in path.relative_to(self._root).parts:
                cur_path = cur_path / part
                flags = os.O_RDONLY | os.O_DIRECTORY
                is_allowed_symlink = cur_path in self._allowed_symlinks
                if not is_allowed_symlink:
                    flags |= os.O_NOFOLLOW
                try:
                    next_fd = os.open(part, flags, dir_fd=cur_fd)
                except OSError as exc:
                    raise OSError(
                        f"cached publish directory moved or changed at path: {path}"
                    ) from exc
                if cur_fd != root_fd:
                    os.close(cur_fd)
                cur_fd = next_fd
                self._verify_pinned(cur_fd, cur_path)
                if is_allowed_symlink and not fd_is_within_root(cur_fd, self._root_id):
                    raise OSError(f"cached publish directory moved outside root: {path}")
            leaf_st = os.fstat(cur_fd)
            if (leaf_st.st_dev, leaf_st.st_ino) != cached_id:
                raise OSError(f"cached publish directory moved or replaced at path: {path}")
        finally:
            if cur_fd != root_fd:
                with suppress(OSError):
                    os.close(cur_fd)

    def fsync_dirs(self, dir_fds: Iterable[int]) -> None:
        """Fsync each unique open directory descriptor, propagating I/O errors."""
        synced: set[int] = set()
        for fd in dir_fds:
            if fd in synced:
                continue
            os.fsync(fd)
            synced.add(fd)

    def ensure_dir(self, directory: Path) -> int:
        dir_abs = Path(os.path.abspath(directory))
        cached = self._fds.get(dir_abs)
        if cached is not None:
            self._verify_cached_dir(cached, dir_abs)
            return cached
        if not dir_abs.is_relative_to(self._root):
            raise ValueError(f"publish directory escapes root {self._root}: {directory}")
        cur_fd = self.ensure_root()
        cur_path = self._root
        for part in dir_abs.relative_to(self._root).parts:
            cur_path = cur_path / part
            existing = self._fds.get(cur_path)
            if existing is not None:
                self._verify_cached_dir(existing, cur_path)
                cur_fd = existing
            else:
                cur_fd = self._open_component(
                    cur_fd, part, cur_path, create=True, contain_id=self._root_id
                )
                self._fds[cur_path] = cur_fd
        return cur_fd

    def journal_existing(self, dest: Path, *, published: list[PublishedEntry]) -> None:
        """Back up and journal an existing file inside its pinned parent dir before replacement."""
        parent_fd = self.ensure_dir(dest.parent)
        leaf_name = dest.name
        try:
            existing_st = os.lstat(leaf_name, dir_fd=parent_fd)
        except FileNotFoundError:
            published.append(
                PublishedEntry(
                    parent_fd=parent_fd, leaf_name=leaf_name, dest=dest, backup_name=None
                )
            )
            return
        if stat.S_ISDIR(existing_st.st_mode):
            raise OSError(f"publish target is a directory: {dest}")
        bak_name = _create_rollback_backup_in_dir(parent_fd, leaf_name, existing_st)
        entry = PublishedEntry(
            parent_fd=parent_fd, leaf_name=leaf_name, dest=dest, backup_name=bak_name
        )
        try:
            published.append(entry)
        except BaseException:
            with suppress(OSError):
                os.unlink(bak_name, dir_fd=parent_fd)
            raise

    def publish_file(
        self,
        staged_src: Path,
        dest: Path,
        *,
        published: list[PublishedEntry],
        preserve_existing_mode: bool = False,
        already_journaled: bool = False,
    ) -> None:
        """Publish *staged_src* at *dest* using dir_fd operations, journaling before rename."""
        parent_fd = self.ensure_dir(dest.parent)
        leaf_name = dest.name
        if not leaf_name or leaf_name in (".", "..") or os.sep in leaf_name:
            raise ValueError(f"invalid publish leaf name: {dest}")
        src_st = staged_src.stat()
        try:
            existing_st = os.lstat(leaf_name, dir_fd=parent_fd)
        except FileNotFoundError:
            existing_st = None
        if existing_st is not None and stat.S_ISDIR(existing_st.st_mode):
            raise OSError(f"publish target is a directory: {dest}")

        mode = ensure_user_rw_mode(src_st.st_mode)
        if (
            preserve_existing_mode
            and existing_st is not None
            and not stat.S_ISLNK(existing_st.st_mode)
        ):
            mode = ensure_user_rw_mode(existing_st.st_mode)

        tmp_fd, tmp_name = _open_unique_temp_in_dir(parent_fd, ".ecc-new-")
        bak_name: str | None = None
        entry: PublishedEntry | None = None
        try:
            _copy_fd_contents(staged_src, tmp_fd, mode=mode, st=src_st)
            self._verify_cached_dir(parent_fd, Path(os.path.abspath(dest.parent)))
            if not already_journaled:
                if existing_st is not None:
                    bak_name = _create_rollback_backup_in_dir(parent_fd, leaf_name, existing_st)
                # Register rollback metadata BEFORE the live rename so an interrupt right after
                # os.replace cannot lose ownership of the destination or its backup.
                entry = PublishedEntry(
                    parent_fd=parent_fd, leaf_name=leaf_name, dest=dest, backup_name=bak_name
                )
                published.append(entry)
            os.replace(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent_fd)
            if (
                not already_journaled
                and bak_name is not None
                and (entry is None or not published or published[-1] is not entry)
            ):
                with suppress(OSError):
                    os.unlink(bak_name, dir_fd=parent_fd)
            raise


def rollback_published(
    published: Sequence[PublishedEntry],
    created_dirs: Sequence[tuple[int, str]],
    *,
    sync: bool = False,
) -> list[str]:
    """Restore replaced files and remove newly created dirs via pinned dir_fds."""
    problems: list[str] = []
    mutated_dir_fds: set[int] = set()
    for entry in reversed(published):
        try:
            if entry.backup_name is None:
                with suppress(FileNotFoundError):
                    os.unlink(entry.leaf_name, dir_fd=entry.parent_fd)
                    mutated_dir_fds.add(entry.parent_fd)
                continue
            bak_st = os.lstat(entry.backup_name, dir_fd=entry.parent_fd)
            try:
                cur_st = os.lstat(entry.leaf_name, dir_fd=entry.parent_fd)
            except FileNotFoundError:
                cur_st = None
            if (
                cur_st is not None
                and not stat.S_ISLNK(bak_st.st_mode)
                and not stat.S_ISLNK(cur_st.st_mode)
                and (bak_st.st_dev, bak_st.st_ino) == (cur_st.st_dev, cur_st.st_ino)
            ):
                # os.replace failed before replacing dest; unlink the redundant hardlink
                # because POSIX rename() is a no-op when both paths share one inode.
                os.unlink(entry.backup_name, dir_fd=entry.parent_fd)
                mutated_dir_fds.add(entry.parent_fd)
            else:
                os.replace(
                    entry.backup_name,
                    entry.leaf_name,
                    src_dir_fd=entry.parent_fd,
                    dst_dir_fd=entry.parent_fd,
                )
                mutated_dir_fds.add(entry.parent_fd)
        except OSError as exc:
            detail = (
                f"{entry.dest}: {exc} (backup retained at {entry.dest.parent / entry.backup_name})"
                if entry.backup_name is not None
                else f"{entry.dest}: {exc}"
            )
            problems.append(detail)
    for parent_fd, dirname in reversed(created_dirs):
        try:
            os.rmdir(dirname, dir_fd=parent_fd)
            mutated_dir_fds.add(parent_fd)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                problems.append(f"rmdir {dirname}: {exc}")
    if sync:
        for dir_fd in mutated_dir_fds:
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                problems.append(f"rollback fsync(fd={dir_fd}): {exc}")
    return problems


def cleanup_published_backups(published: Sequence[PublishedEntry]) -> None:
    """Remove sibling rollback backups after a publication transaction commits."""
    for entry in published:
        if entry.backup_name is not None:
            with suppress(OSError):
                os.unlink(entry.backup_name, dir_fd=entry.parent_fd)


def publish_staged_files(
    root: Path,
    staged_files: Sequence[tuple[Path, Path]],
    extra_dirs: Sequence[Path] = (),
    *,
    anchor: Path | None = None,
    pinned_dirs: Mapping[Path, tuple[int, int]] | None = None,
    allowed_symlink_dirs: Iterable[Path] = (),
) -> None:
    """Atomically publish *staged_files* and *extra_dirs* under *root* via pinned dir_fds."""
    published: list[PublishedEntry] = []
    with PinnedDirectoryCache(
        root,
        anchor=anchor,
        pinned_dirs=pinned_dirs,
        allowed_symlink_dirs=allowed_symlink_dirs,
    ) as dir_cache:
        try:
            for directory in extra_dirs:
                dir_cache.ensure_dir(directory)
            for staged_src, dest in staged_files:
                dir_cache.publish_file(staged_src, dest, published=published)
        except BaseException as exc:
            rollback_problems = rollback_published(published, dir_cache.created_dirs)
            if rollback_problems and isinstance(exc, Exception):
                raise OSError(f"{exc}; rollback failed: {'; '.join(rollback_problems)}") from exc
            raise
        cleanup_published_backups(published)


def find_files(directory: str, key: str):
    result_files = []
    for root, _dirs, files in os.walk(directory):
        for file in files:
            if file.endswith(f"{key}"):
                result_files.append(os.path.join(root, file))
    return result_files


def file_digest(path: Path | str | None) -> tuple[str, int] | None:
    if not path:
        return None
    value = Path(path)
    try:
        st = value.stat()
        if not stat.S_ISREG(st.st_mode):
            return None
        digest = hashlib.sha256()
        with value.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest(), st.st_size
