"""Safe workspace tree copying with read-only hardlinks for completed upstream steps."""

import os
import shutil
from collections.abc import Callable
from pathlib import Path

_ALWAYS_COPY_TOP_DIRS = frozenset({"home", "config", "log"})
_ALWAYS_COPY_SUFFIXES = frozenset({".json", ".tcl", ".toml"})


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
    return src_path.suffix.lower() not in _ALWAYS_COPY_SUFFIXES


def copy_workspace_tree(
    source: Path,
    staging: Path,
    *,
    hardlink_top_dirs: frozenset[str] = frozenset(),
    ignore: Callable[[str, list[str]], list[str]] | None = None,
) -> None:
    """Copy *source* into *staging*, hardlinking immutable upstream step artifacts.

    Mutable control surfaces (``home/``, ``config/``, ``log/``), symlinks, and
    rewritable metadata files (``.json``, ``.tcl``, ``.toml``) are always copied
    so the source workspace remains byte-identical and isolated from path
    rewrites or later step mutations. Cross-device or permission failures fall
    back transparently to ``shutil.copy2``.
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
