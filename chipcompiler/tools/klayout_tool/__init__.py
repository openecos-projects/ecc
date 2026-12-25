from chipcompiler.data.step_config_reads import ConfigRead

from .builder import build_step, build_step_config, build_step_space
from .cli import resolve_klayout_bin, resolve_klayout_bin_or_none, run_klayout_batch
from .image import save_snapshot_image
from .lvsdb import LvsdbReport, parse_lvsdb
from .lyrdb import LyrdbReport, parse_lyrdb
from .module import KlayoutModule
from .runner import run_step, save_gds_image
from .utility import is_eda_exist
from .viewer import view_gds

#: KLayout steps read PDK decks/scripts and optional step parameters.
#: ``chip_finish`` additionally reads floorplan IO-cell / bondpad settings so
#: preflight and bounded-flow invalidation track native bondpad configuration.
STEP_CONFIG_READS: dict[str, tuple[ConfigRead, ...]] = {
    "chip_finish": (
        ConfigRead("floorplan", ("io_placer", "mode")),
        ConfigRead("floorplan", ("io_placer", "io_cell", "definition_file_path")),
        ConfigRead("floorplan", ("io_placer", "io_cell", "bond_pad")),
    ),
}

__all__ = [
    "STEP_CONFIG_READS",
    "is_eda_exist",
    "build_step",
    "build_step_space",
    "build_step_config",
    "run_step",
    "KlayoutModule",
    "LyrdbReport",
    "LvsdbReport",
    "parse_lyrdb",
    "parse_lvsdb",
    "resolve_klayout_bin",
    "resolve_klayout_bin_or_none",
    "run_klayout_batch",
    "save_gds_image",
    "save_snapshot_image",
    "view_gds",
]
