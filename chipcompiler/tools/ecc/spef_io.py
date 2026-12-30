"""SPEF identity is independent of transport compression."""

from pathlib import Path

from chipcompiler.data.artifacts.spef import RCX_SUMMARY_FILENAME as RCX_SUMMARY_FILENAME
from chipcompiler.data.artifacts.spef import RcxSummaryEntry as RcxSummaryEntry
from chipcompiler.data.artifacts.spef import find_spef_files as find_spef_files
from chipcompiler.data.artifacts.spef import is_spef_path as is_spef_path
from chipcompiler.data.artifacts.spef import load_rcx_summary as load_rcx_summary
from chipcompiler.data.artifacts.spef import ordered_spefs as ordered_spefs
from chipcompiler.data.artifacts.spef import (
    read_spef_electrical_summary as read_spef_electrical_summary,
)
from chipcompiler.data.artifacts.spef import resolve_corner_spef as resolve_corner_spef
from chipcompiler.data.artifacts.spef import spef_candidates as spef_candidates
from chipcompiler.data.artifacts.spef import spef_logical_stem as spef_logical_stem
from chipcompiler.data.artifacts.spef import (
    verify_spef_against_summary as verify_spef_against_summary,
)
from chipcompiler.storage.artifacts.spef import published_spefs as published_spefs


def supports_gzip_spef(native: object) -> bool:
    supports = getattr(native, "supports_gzip_spef", None)
    return callable(supports) and supports() is True


def init_spef(native, path, *, directory: Path | None = None) -> bool:
    """Older readers need a plain file only for the duration of spef_init."""
    from chipcompiler.utility.gzip import uncompressed_path

    if Path(path).suffix == ".gz" and not supports_gzip_spef(native):
        with uncompressed_path(path, directory=directory) as plain:
            return native.spef_init(plain) is True
    return native.spef_init(path) is True
