"""Streaming reads and atomic publication of workspace products."""

import errno
import gzip
import io
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TextIO
from uuid import uuid4

_CHUNK = 256 * 1024


class _DigestFile(io.FileIO):
    """Feed an optional digest with the on-disk bytes before gzip decoding."""

    def __init__(self, path: Path, digest):
        super().__init__(path, "rb")
        self.digest = digest

    def readinto(self, buffer):
        size = super().readinto(buffer)
        if size:
            self.digest.update(memoryview(buffer)[:size])
        return size


@contextmanager
def open_text_maybe_gzip(
    path: str | Path, encoding: str = "utf-8", errors: str = "strict", *, digest=None
) -> Iterator[TextIO]:
    path = Path(path)
    raw = _DigestFile(path, digest) if digest is not None else io.FileIO(path, "rb")
    with io.BufferedReader(raw, buffer_size=_CHUNK) as source:
        magic = source.peek(2)[:2]
        if path.suffix == ".gz" or magic == b"\x1f\x8b":
            if not magic:
                raise EOFError(f"Empty gzip file: {path}")
            with gzip.open(source, "rt", encoding=encoding, errors=errors) as stream:
                yield stream
        else:
            with io.TextIOWrapper(source, encoding=encoding, errors=errors) as stream:
                yield stream


@contextmanager
def _publication(target: Path) -> Iterator[Path]:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        yield temporary
        os.replace(temporary, target)
    finally:
        # replace is a no-op when both names already refer to the same inode.
        temporary.unlink(missing_ok=True)


@contextmanager
def atomic_gzip(target: Path, *, compresslevel: int = 1) -> Iterator[gzip.GzipFile]:
    with _publication(target) as temporary, temporary.open("xb") as raw:
        with gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, compresslevel=compresslevel, mtime=0
        ) as stream:
            yield stream
        raw.flush()
        os.fsync(raw.fileno())
        if not raw.tell():
            raise OSError(f"Empty compressed output: {target}")


def compress_file_atomic(
    source: Path,
    target: Path,
    *,
    compresslevel: int = 1,
    remove_source: bool = False,
    verify: bool = False,
) -> None:
    with source.open("rb") as stream, atomic_gzip(target, compresslevel=compresslevel) as out:
        shutil.copyfileobj(stream, out, _CHUNK)
    if verify:
        verify_gzip_file(target)
    if remove_source:
        source.unlink(missing_ok=True)


def verify_gzip_file(path: Path) -> None:
    if not path.stat().st_size:
        raise EOFError(f"Empty gzip file: {path}")
    with gzip.open(path, "rb") as stream:
        while stream.read(_CHUNK):
            pass


def link_or_copy_atomic(source: Path, target: Path) -> None:
    with _publication(target) as temporary:
        # Even a temporary hardlink would break a sealed generation's single-link invariant.
        if ".generations" not in source.parts:
            with suppress(OSError):
                os.link(source, temporary)
                return
        shutil.copy2(source, temporary)


def move_file_atomic(source: Path, target: Path) -> None:
    """Move *source* to *target* atomically, falling back across filesystems."""
    source = Path(source)
    target = Path(target)
    if target.exists():
        try:
            if os.path.samefile(source, target):
                if source.resolve() != target.resolve():
                    source.unlink(missing_ok=True)
                return
        except OSError:
            pass
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        with _publication(target) as temporary:
            shutil.copy2(source, temporary)
        source.unlink(missing_ok=True)


def unlink_target_if_exists(path: str | os.PathLike[str]) -> None:
    Path(path).unlink(missing_ok=True)
