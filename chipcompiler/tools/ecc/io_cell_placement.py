"""Check the iFP IO cell placement-file settings before the floorplan runs."""

from collections.abc import Mapping
from pathlib import Path


def io_cell_placement_file(floorplan: Mapping[str, object], config_dir: Path) -> Path | None:
    """The IO cell placement file a floorplan config asks iFP to read, if any.

    ``io_placer.io_cell.mode = "file"`` makes iFP place every pad, power,
    filler and ring cell from ``io_cell.file_path`` instead of placing them
    itself. iFP resolves a relative path against the floorplan config
    directory, and so does this check. Returns ``None`` in ``auto`` mode.

    Raises ValueError when file mode cannot take effect: the IO placer is not
    in ``io_cell`` mode (iFP would ignore the file), the path is empty, or
    the file does not exist.
    """
    io_placer = floorplan.get("io_placer")
    io_cell = io_placer.get("io_cell") if isinstance(io_placer, Mapping) else None
    if not isinstance(io_placer, Mapping) or not isinstance(io_cell, Mapping):
        return None
    mode = io_cell.get("mode", "auto")
    if mode == "auto":
        return None
    if mode != "file":
        raise ValueError(f"floorplan.io_placer.io_cell.mode must be auto or file, not {mode!r}")
    if io_placer.get("mode") != "io_cell":
        raise ValueError(
            "floorplan.io_placer.io_cell.mode = file needs floorplan.io_placer.mode = io_cell"
        )
    file_path = io_cell.get("file_path", "")
    if not isinstance(file_path, str) or not file_path:
        raise ValueError(
            "floorplan.io_placer.io_cell.mode = file needs floorplan.io_placer.io_cell.file_path"
        )
    path = Path(file_path) if Path(file_path).is_absolute() else config_dir / file_path
    if not path.is_file():
        raise ValueError(f"IO cell placement file not found: {path}")
    return path
