"""SPEF filenames and logical corner identities across compression formats."""

from pathlib import Path


def is_spef_path(path: str | Path) -> bool:
    return Path(path).name.endswith((".spef", ".spef.gz"))


def spef_logical_stem(path: str | Path) -> str:
    return Path(path).name.removesuffix(".gz").removesuffix(".spef")


def find_spef_files(directory: Path, *, accepted: tuple[Path, ...] = ()) -> list[Path]:
    paths = accepted or tuple(
        sorted(p for p in directory.glob("*.spef*") if is_spef_path(p) and p.is_file())
    )
    stems = set()
    for path in paths:
        stem = spef_logical_stem(path)
        if (
            not is_spef_path(path)
            or path.parent != directory
            or path.is_symlink()
            or not stem
            or stem in stems
        ):
            raise ValueError(f"Invalid or duplicate SPEF corner: {path}")
        stems.add(stem)
    return list(paths)
