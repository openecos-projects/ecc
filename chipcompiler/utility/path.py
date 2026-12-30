#!/usr/bin/env python
import os
from pathlib import Path
from typing import TypeAlias

PathArg: TypeAlias = str | os.PathLike[str]
FileIdentity: TypeAlias = tuple[int, int, int, int]


class MissingPathError(ValueError):
    """A required workspace path is absent."""


def require_path(value: PathArg | None, what: str) -> Path:
    """Return *value* as a Path, raising MissingPathError when it is unset."""
    if value is None or value == "":
        raise MissingPathError(f"{what} path is not set")
    return Path(value)


def optional_path(path: str | Path | None) -> Path | None:
    return Path(path) if path else None


def path_list(paths: list) -> list[Path]:
    return [Path(path) for path in paths if path]


def path_text(path) -> str:
    return "" if path is None else str(path)


def path_texts(paths: list) -> list[str]:
    return [path_text(path) for path in paths if path is not None]


def resolve_within(root: Path, path: Path, *, message: str = "Path escapes its root") -> Path:
    """Resolve an existing path and require it to be inside the existing root."""
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root.resolve(strict=True)):
        raise ValueError(message)
    return resolved


def resolve_relative_child(base: Path, directory: Path, raw: object) -> Path | None:
    if not isinstance(raw, str) or not raw.strip() or Path(raw).is_absolute():
        return None
    candidate = (base / raw).resolve()
    return (
        candidate
        if candidate != directory.resolve() and path_is_within(candidate, directory)
        else None
    )


def path_is_within(path: Path, directory: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(directory).resolve())
    except OSError:
        return False


def file_identity(path: Path) -> FileIdentity:
    """Return ``(st_dev, st_ino, st_size, st_mtime_ns)`` for replacement detection."""
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def is_gzip_path(path: Path) -> bool:
    return path.suffix.lower() == ".gz"


def has_gzip_magic(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(2) == b"\x1f\x8b"


def stringify_paths(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {key: stringify_paths(item) for key, item in value.items()}
    if isinstance(value, list):
        return [stringify_paths(item) for item in value]
    return value
