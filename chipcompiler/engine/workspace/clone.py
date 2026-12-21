"""Safe workspace tree copying with read-only hardlinks for completed upstream steps."""

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from chipcompiler.storage.generation.lock import STEP_STORE_LOCK_NAME

_ALWAYS_COPY_TOP_DIRS = frozenset({"home", "config", "log"})
_ALWAYS_COPY_SUFFIXES = frozenset({".json", ".tcl", ".toml"})
STEP_GENERATION_ENTRIES = frozenset(
    {".generations", ".staging", ".quarantine", STEP_STORE_LOCK_NAME, "commit-pointer.json"}
)


def _should_hardlink(source_root: Path, src_path: Path, hardlink_top_dirs: frozenset[str]) -> bool:
    if not hardlink_top_dirs or src_path.is_symlink():
        return False
    try:
        relative = src_path.relative_to(source_root)
    except ValueError:
        return False
    if not relative.parts:
        return False
    top = relative.parts[0]
    if top in _ALWAYS_COPY_TOP_DIRS or top not in hardlink_top_dirs:
        return False
    return (
        src_path.suffix.lower() not in _ALWAYS_COPY_SUFFIXES
        and STEP_GENERATION_ENTRIES.isdisjoint(relative.parts)
    )


def copy_workspace_tree(
    source: Path,
    staging: Path,
    *,
    hardlink_top_dirs: frozenset[str] = frozenset(),
    ignore: Callable[[str, list[str]], list[str]] | None = None,
) -> None:
    """Copy *source* into *staging*, hardlinking immutable upstream step artifacts.

    Mutable control surfaces (``home/``, ``config/``, ``log/``), symlinks, and
    rewritable metadata files (``.json``, ``.tcl``, ``.toml``), and generation
    state are always copied. Sealed generation files require independent inodes.
    Cross-device or permission failures fall back transparently to ``shutil.copy2``.
    """
    source_root = source.resolve()

    def copy_entry(src: str, dst: str) -> str:
        src_path = Path(src)
        if _should_hardlink(source_root, src_path, hardlink_top_dirs):
            try:
                os.link(src, dst)
                return dst
            except OSError:
                pass
        return shutil.copy2(src, dst)

    shutil.copytree(source_root, staging, ignore=ignore, copy_function=copy_entry)
    for directory, children, _ in os.walk(staging):
        # Keep committed generation trees sealed. The other directories were
        # created by copytree and can be made writable without touching files.
        if ".generations" in children:
            children.remove(".generations")
        path = Path(directory)
        mode = stat.S_IMODE(path.stat().st_mode)
        writable_mode = mode | stat.S_IWUSR | stat.S_IXUSR
        if writable_mode != mode:
            path.chmod(writable_mode)


def remove_workspace_copy(root: Path) -> None:
    """Remove a workspace copy, including sealed directories and shared files."""

    def retry(
        remove: Callable[..., None],
        name: str,
        exc_info: tuple[type[BaseException], BaseException, TracebackType | None],
    ) -> None:
        error = exc_info[1]
        if isinstance(error, FileNotFoundError):
            return
        path = Path(name)
        if (
            not isinstance(error, PermissionError)
            or remove not in (os.unlink, os.rmdir)
            or path == root
        ):
            raise error
        # Unlink permission is on the parent. A file inode may belong to the source.
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            os.fchmod(fd, mode | stat.S_IWUSR | stat.S_IXUSR)
            remove(path.name, dir_fd=fd)
        finally:
            os.close(fd)

    shutil.rmtree(root, onerror=retry)
