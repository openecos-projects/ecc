"""Bounded, no-follow reads of an existing ECC artifact tree.

Analysis must not invoke project repair, take write locks, or resolve a user
artifact path outside the authorized root. Descriptor-relative reads also
keep a directory replacement from redirecting an in-progress query.
"""

import gzip
import hashlib
import io
import json
import math
import os
import stat
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

MIB = 1024 * 1024
_DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_REGULAR = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
Stamp = tuple[int, int, int, int, int]


def _finite_float(token: str) -> float | None:
    value = float(token)
    return value if math.isfinite(value) else None


def _stamp(st: os.stat_result) -> Stamp:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _relative(path: Path) -> bool:
    return not path.is_absolute() and ".." not in path.parts and "\x00" not in str(path)


@contextmanager
def open_directory(root: Path, relative: Path) -> Iterator[int]:
    if not _relative(relative):
        raise ValueError("Invalid artifact directory")
    fd = os.open(root, _DIRECTORY)
    try:
        for name in relative.parts:
            parent = fd
            fd = os.open(name, _DIRECTORY, dir_fd=parent)
            os.close(parent)
        yield fd
    finally:
        os.close(fd)


class ArtifactTree:
    """Keep only read dependencies and their identities for optimistic checks."""

    def __init__(self, path: Path):
        self.path = path
        self._tracked: dict[Path, Stamp | None] = {}
        self._changed = False
        self._membership: dict[Path, list[tuple[Path, int | None]]] = {}
        self._controls: dict[Path, str] = {}

    def _record(self, relative: Path, stamp: Stamp | None) -> None:
        if self._tracked.setdefault(relative, stamp) != stamp:
            self._changed = True

    def _stat(self, relative: Path) -> Stamp | None:
        try:
            with open_directory(self.path, relative.parent) as parent:
                st = os.stat(relative.name, dir_fd=parent, follow_symlinks=False)
            return _stamp(st)
        except (OSError, ValueError):
            return None

    def unchanged(self) -> bool:
        # File timestamps can have coarser resolution than two consecutive saves.
        # Recheck the ledger bytes and the complete set of frozen inputs too.
        if self._changed or not all(
            self._stat(key) == previous for key, previous in self._tracked.items()
        ):
            return False
        for folder, members in self._membership.items():
            if self.entries(folder, limit=len(members)) != members:
                return False
        return (
            all(
                self.digest(path, limit=16 * MIB) == digest
                for path, digest in self._controls.items()
            )
            and not self._changed
        )

    @contextmanager
    def _open(self, relative: Path, limit: int) -> Iterator[BinaryIO]:
        if not relative.name or not _relative(relative) or limit < 0:
            raise ValueError("Invalid artifact name")
        try:
            with open_directory(self.path, relative.parent) as parent:
                fd = os.open(relative.name, _REGULAR, dir_fd=parent)
        except FileNotFoundError:
            # An entire step directory may be published after the first read.
            self._record(relative, None)
            raise
        except OSError:
            self._record(relative, self._stat(relative))
            raise
        try:
            st = os.fstat(fd)
            self._record(relative, _stamp(st))
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                raise ValueError("Artifact is not a bounded regular file")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                yield handle
            self._record(relative, _stamp(os.fstat(fd)))
        finally:
            os.close(fd)

    def read_bytes(self, relative: Path | str, *, limit: int = 4 * MIB) -> bytes | None:
        try:
            with self._open(Path(relative), limit) as handle:
                value = handle.read(limit + 1)
            if len(value) > limit:
                return None
            key = Path(relative)
            if key.parent in (Path("."), Path("home")) or key.name == "head.json":
                digest = hashlib.sha256(value).hexdigest()
                if self._controls.setdefault(key, digest) != digest:
                    self._changed = True
            return value
        except (OSError, ValueError):
            return None

    def read_json(self, relative: Path | str, *, limit: int = 16 * MIB) -> dict | list | None:
        """Optional JSON may be absent, corrupt or gzip encoded. Bound both sizes."""
        data = self.read_bytes(relative, limit=limit)
        if not data:
            return None
        try:
            if Path(relative).suffix == ".gz":
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                    data = compressed.read(limit + 1)
                if len(data) > limit:
                    return None
            parsed = json.loads(data, parse_constant=lambda _: None, parse_float=_finite_float)
            return parsed if isinstance(parsed, (dict, list)) else None
        except (ValueError, OSError, EOFError, RecursionError, zlib.error):
            return None

    def digest(self, relative: Path | str, *, limit: int = 64 * MIB) -> str | None:
        """Hash the stored bytes. Never read a growing stream past its budget."""
        try:
            with self._open(Path(relative), limit) as handle:
                digest = hashlib.sha256()
                remaining = limit
                while chunk := handle.read(min(MIB, remaining + 1)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        return None
                    digest.update(chunk)
                return digest.hexdigest()
        except (OSError, ValueError):
            return None

    def entries(
        self, folder: Path | str, *, limit: int = 512
    ) -> list[tuple[Path, int | None]] | None:
        """Enumerate a complete, safe input set or fail closed on any omission."""
        folder = Path(folder)
        result: list[tuple[Path, int | None]] = []
        try:
            with open_directory(self.path, folder) as fd, os.scandir(fd) as entries:
                if folder.parts:
                    self._record(folder, _stamp(os.fstat(fd)))
                for entry in entries:
                    if len(result) >= limit:
                        return None
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        result.append((folder / entry.name, st.st_size))
                    elif stat.S_ISDIR(st.st_mode):
                        result.append((folder / entry.name, None))
                    else:
                        return None
        except (OSError, ValueError):
            if folder.parts and _relative(folder):
                self._record(folder, self._stat(folder))
            return None
        result.sort()
        if self._membership.setdefault(folder, result.copy()) != result:
            self._changed = True
        return result

    def files(self, directory: Path | str, *, limit: int = 512) -> list[Path]:
        rows = self.entries(directory, limit=limit)
        return [key for key, _ in rows] if rows else []
