"""Default operations for callers using the public Replay API outside a worker."""

from pathlib import Path

from chipcompiler.replay import operations


def _native() -> operations.NativeCapture:
    from chipcompiler.tools.replay import native_capture

    return native_capture()


def _input_geometry(workspace, step) -> Path | None:
    from chipcompiler.tools.replay import resolve_input_geometry

    return resolve_input_geometry(workspace, step)


def _spefs(directory: Path) -> list[Path]:
    from chipcompiler.storage.artifacts.spef import published_spefs

    return published_spefs(directory)


operations.default_native = _native
operations.default_input_geometry = _input_geometry
operations.default_spefs = _spefs
