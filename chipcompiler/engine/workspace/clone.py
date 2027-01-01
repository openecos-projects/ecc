"""Safe workspace tree copying with read-only hardlinks for completed upstream steps."""

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

from chipcompiler.storage.generation.lock import STEP_STORE_LOCK_NAME
from chipcompiler.storage.generation.tree import remove_workspace_tree
from chipcompiler.utility.file import ensure_path_user_rw

remove_workspace_copy = remove_workspace_tree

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
    if src_path.suffix.lower() in _ALWAYS_COPY_SUFFIXES or not STEP_GENERATION_ENTRIES.isdisjoint(
        relative.parts
    ):
        return False
    # Fall back to an independent writable copy for legacy read-only source artifacts.
    try:
        mode = stat.S_IMODE(src_path.lstat().st_mode)
    except OSError:
        return False
    return (mode & (stat.S_IRUSR | stat.S_IWUSR)) == (stat.S_IRUSR | stat.S_IWUSR)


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
        copied = shutil.copy2(src, dst)
        ensure_path_user_rw(copied)
        return copied

    shutil.copytree(source_root, staging, ignore=ignore, copy_function=copy_entry)
    for directory, _children, _ in os.walk(staging):
        ensure_path_user_rw(directory, is_dir=True)
