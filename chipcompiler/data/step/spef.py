"""RCX produces exactly one representation per design, corner and temperature."""

import gzip
from pathlib import Path


def spef_files(directory: Path) -> list[Path]:
    return sorted(
        p for pattern in ("*.spef", "*.spef.gz") for p in directory.glob(pattern) if p.is_file()
    )


def resolve_spef(path: Path) -> Path:
    plain = path.with_name(path.name.removesuffix(".gz"))
    zipped = plain.with_name(plain.name + ".gz")
    if plain.is_file() and zipped.is_file():
        raise ValueError(f"Ambiguous SPEF artifacts: {plain} and {zipped}")
    if zipped.is_file():
        return zipped
    return plain if plain.is_file() else path


def read_spef_text(path: Path, *, errors: str = "strict"):
    opener = gzip.open if path.name.endswith(".gz") else open
    return opener(path, "rt", encoding="utf-8", errors=errors)
