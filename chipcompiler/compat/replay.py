"""Default operations for callers using the public Replay API outside a worker."""

from pathlib import Path

from chipcompiler.replay import operations


def _native() -> operations.NativeCapture:
    from chipcompiler.tools.replay import native_capture

    return native_capture()


def _spefs(directory: Path) -> list[Path]:
    from chipcompiler.storage.artifacts.spef import published_spefs

    return published_spefs(directory)


operations.default_native = _native
operations.default_spefs = _spefs
