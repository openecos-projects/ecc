"""RCX produces exactly one representation per design, corner and temperature."""

from pathlib import Path

from chipcompiler.data.artifacts.spef import spef_candidates
from chipcompiler.utility.compressed_io import open_text_maybe_gzip as read_spef_text

__all__ = ["read_spef_text", "resolve_spef", "spef_files"]


def spef_files(directory: Path) -> list[Path]:
    return [path for path in spef_candidates(directory) if path.is_file()]


def resolve_spef(path: Path) -> Path:
    plain = path.with_name(path.name.removesuffix(".gz"))
    zipped = plain.with_name(plain.name + ".gz")
    if plain.is_file() and zipped.is_file():
        raise ValueError(f"Ambiguous SPEF artifacts: {plain} and {zipped}")
    if zipped.is_file():
        return zipped
    return plain if plain.is_file() else path
