#!/usr/bin/env python
import gzip
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from chipcompiler.utility.path import PathArg


@contextmanager
def uncompressed_path(path: PathArg, directory: PathArg | None = None) -> Iterator[PathArg]:
    """Expose gzip input to plain-file readers, removing the temporary copy on exit."""
    source_path = Path(path)
    if source_path.suffix != ".gz":
        yield path
        return
    if directory is not None:
        Path(directory).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ecc-gunzip-", dir=directory) as scratch:
        target = Path(scratch) / source_path.stem
        with gzip.open(source_path, "rb") as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)
        yield os.fspath(target)



@contextmanager
def uncompressed_path(path: PathArg, directory: PathArg | None = None) -> Iterator[PathArg]:
    """Expose gzip input to plain-file readers, removing the temporary copy on exit."""
    source_path = Path(path)
    if source_path.suffix != ".gz":
        yield path
        return
    if directory is not None:
        Path(directory).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ecc-gunzip-", dir=directory) as scratch:
        target = Path(scratch) / source_path.stem
        with gzip.open(source_path, "rb") as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)
        yield os.fspath(target)


@contextmanager
def open_text_maybe_gzip(
    path: str | os.PathLike,
    encoding: str = "utf-8",
    errors: str = "ignore",
):
    """Stream text from *path*, decompressing only when it starts with gzip magic bytes.

    The content decides, not the suffix: some tools write plain text into a
    .gz-named file (e.g. yosys built without zlib, or flows that fall back to
    plain output for netlists larger than 2 GiB), and a gzipped DEF or CDL may
    carry no .gz suffix at all.
    """
    path_obj = Path(path)
    with path_obj.open("rb") as file:
        is_gzip = file.read(2) == b"\x1f\x8b"
    if is_gzip:
        with gzip.open(path_obj, "rt", encoding=encoding, errors=errors) as file:
            yield file
        return

    with path_obj.open("r", encoding=encoding, errors=errors) as file:
        yield file


def read_text_maybe_gzip(
    path: str | os.PathLike,
    encoding: str = "utf-8",
    errors: str = "ignore",
) -> str:
    with open_text_maybe_gzip(path, encoding=encoding, errors=errors) as file:
        return file.read()


def write_text_maybe_gzip(
    path: str | os.PathLike,
    text: str,
    encoding: str = "utf-8",
) -> None:
    path_obj = Path(path)
    if path_obj.suffix == ".gz":
        with gzip.open(path_obj, "wt", encoding=encoding) as file:
            file.write(text)
        return

    with path_obj.open("w", encoding=encoding) as file:
        file.write(text)


def compress_file_to_gzip(source: PathArg, target: PathArg, chunk_size: int = 1024 * 1024) -> None:
    """Stream-compress *source* into *target* in bounded chunks, then remove *source*."""
    source_path = Path(source)
    target_path = Path(target)
    staged_path = target_path.with_name(f"{target_path.name}.part")
    try:
        with source_path.open("rb") as src, gzip.open(staged_path, "wb") as dst:
            shutil.copyfileobj(src, dst, length=chunk_size)
        staged_path.replace(target_path)
    except Exception:
        staged_path.unlink(missing_ok=True)
        raise
    source_path.unlink(missing_ok=True)
