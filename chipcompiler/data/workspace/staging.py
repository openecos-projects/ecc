"""Identify staging siblings left by workspace refresh."""

from collections.abc import Iterable
from pathlib import Path


def refresh_staging_siblings(target: Path, siblings: Iterable[Path] | None = None) -> list[Path]:
    prefix = f".{target.name}.staging-"
    return [
        sibling
        for sibling in (target.parent.iterdir() if siblings is None else siblings)
        if sibling.name.startswith(prefix) and (sibling.is_symlink() or sibling.is_dir())
    ]
