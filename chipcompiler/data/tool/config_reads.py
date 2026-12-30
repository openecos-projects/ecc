"""Which workspace configs a flow step reads, as each tool declares them.

Every flow-step tool package declares ``STEP_CONFIG_READS`` (see
:class:`chipcompiler.runtime.spi.tool.ToolModule`): for each step it runs, the
workspace configs (``config/<key>_ecc.json``) the step reads, each narrowed to
the fields it reads when it reads only part of a shared config. Run preflight
and ``ecc config`` use the config keys; parameter invalidation also matches
the fields, so a parameter reruns only the steps that read what it writes.
"""

from collections.abc import Sequence
from typing import NamedTuple

from chipcompiler.data.types import SkippableStepEnum, StepEnum, ToolName


class ConfigRead(NamedTuple):
    """A workspace config a step reads; an empty *path* reads the whole file."""

    key: str
    path: tuple[str, ...] = ()

    def overlaps(self, key: str, path: Sequence[str]) -> bool:
        """Whether a write to *key* at JSON *path* changes what this read sees."""
        shared = min(len(self.path), len(path))
        return key == self.key and tuple(path[:shared]) == self.path[:shared]


#: The workspace configs each ECC-Tools step reads (``ToolModule``).
ECC_READS: dict[str, tuple[ConfigRead, ...]] = {
    StepEnum.PRE_FLOORPLAN: (ConfigRead("db"), ConfigRead("floorplan")),
    StepEnum.MACRO_PLACEMENT: (
        ConfigRead("db"),
        ConfigRead("floorplan", ("macro_placer",)),
        ConfigRead("floorplan", ("io_placer",)),
        ConfigRead("routing", ("RT", "-bottom_routing_layer")),
        ConfigRead("routing", ("RT", "-top_routing_layer")),
        ConfigRead("macro_location"),
    ),
    StepEnum.POST_FLOORPLAN: (
        ConfigRead("db"),
        ConfigRead("floorplan"),
        ConfigRead("routing", ("RT", "-bottom_routing_layer")),
        ConfigRead("routing", ("RT", "-top_routing_layer")),
        ConfigRead("macro_location"),
    ),
    StepEnum.PLACEMENT: (ConfigRead("db"),),
    StepEnum.CTS: (ConfigRead("db"), ConfigRead("cts")),
    StepEnum.ROUTING: (ConfigRead("db"), ConfigRead("routing")),
    StepEnum.DRC: (ConfigRead("db"), ConfigRead("drc")),
    StepEnum.ANTENNA_CHECK: (ConfigRead("db"),),
    StepEnum.LEGALIZATION: (ConfigRead("db"),),
    StepEnum.FILLER: (ConfigRead("db"), ConfigRead("filler")),
    StepEnum.RCX: (ConfigRead("db"), ConfigRead("rcx")),
    StepEnum.STA: (ConfigRead("db"), ConfigRead("rcx"), ConfigRead("sta")),
    StepEnum.EMIR: (ConfigRead("db"), ConfigRead("emir")),
}

#: The workspace configs each DreamPlace step reads (``ToolModule``). A timing
#: step hands the whole STA config to DreamPlace's native timer.
DREAMPLACE_READS: dict[str, tuple[ConfigRead, ...]] = {
    StepEnum.MACRO_PLACEMENT: (ConfigRead("dreamplace"), ConfigRead("macro_location")),
    StepEnum.PLACEMENT: (ConfigRead("dreamplace"), ConfigRead("sta")),
    SkippableStepEnum.DIFF_OPT: (ConfigRead("dreamplace"), ConfigRead("sta")),
    StepEnum.DIFF_SIZING: (ConfigRead("dreamplace"), ConfigRead("sta")),
    StepEnum.LEGALIZATION: (ConfigRead("dreamplace"),),
}

#: Preplace reads DB, VT suffixes and routing bounds. Timing optimization also
#: reads STA Liberty, the full Sizer config and DreamPlace's legalization config.
_PREPLACE_READS = (
    ConfigRead("db"),
    ConfigRead("sizer", ("vt_suffixes",)),
    ConfigRead("routing", ("RT", "-bottom_routing_layer")),
    ConfigRead("routing", ("RT", "-top_routing_layer")),
)
_TIMING_OPT_READS = (
    ConfigRead("db"),
    ConfigRead("sizer"),
    ConfigRead("sta", ("liberty",)),
    ConfigRead("routing", ("RT", "-bottom_routing_layer")),
    ConfigRead("routing", ("RT", "-top_routing_layer")),
    ConfigRead("dreamplace"),
)
SIZER_READS: dict[str, tuple[ConfigRead, ...]] = {
    StepEnum.PREPLACE: _PREPLACE_READS,
    SkippableStepEnum.TIMING_OPT: _TIMING_OPT_READS,
}

#: Unified C++20 ecc-placeopt reads DB, DreamPlace/Sizer/CTS/Routing configs,
#: and STA Liberty according to the stage it runs.
_PLACEOPT_UNIFIED_READS = (
    ConfigRead("db"),
    ConfigRead("dreamplace"),
    ConfigRead("sizer"),
    ConfigRead("cts"),
    ConfigRead("routing"),
    ConfigRead("sta", ("liberty",)),
)
_PLACEOPT_PREPLACE_READS = (
    ConfigRead("db"),
    ConfigRead("sizer", ("vt_suffixes",)),
    ConfigRead("sizer", ("setup_stage",)),
    ConfigRead("sizer", ("captbl",)),
    ConfigRead("sizer", ("late_temp_c",)),
    ConfigRead("sizer", ("max_fanout",)),
    ConfigRead("sizer", ("max_utilization",)),
    ConfigRead("sizer", ("dont_use",)),
    ConfigRead("sta", ("liberty",)),
    ConfigRead("routing", ("RT", "-bottom_routing_layer")),
    ConfigRead("routing", ("RT", "-top_routing_layer")),
)
_PLACEOPT_PLACEMENT_READS = (
    ConfigRead("db"),
    ConfigRead("dreamplace"),
    ConfigRead("sizer", ("vt_suffixes",)),
    ConfigRead("sizer", ("setup_stage",)),
    ConfigRead("sizer", ("captbl",)),
    ConfigRead("sizer", ("late_temp_c",)),
    ConfigRead("sizer", ("max_fanout",)),
    ConfigRead("sizer", ("max_utilization",)),
    ConfigRead("sizer", ("dont_use",)),
    ConfigRead("sta", ("liberty",)),
    ConfigRead("routing", ("RT", "-bottom_routing_layer")),
    ConfigRead("routing", ("RT", "-top_routing_layer")),
)
_PLACEOPT_LEGALIZATION_READS = (
    ConfigRead("db"),
    ConfigRead("dreamplace"),
)
_PLACEOPT_ROUTING_READS = (
    ConfigRead("db"),
    ConfigRead("sizer"),
    ConfigRead("sta", ("liberty",)),
    ConfigRead("routing"),
)
PLACEOPT_READS: dict[str, tuple[ConfigRead, ...]] = {
    ToolName.PLACEOPT.value: _PLACEOPT_UNIFIED_READS,
    StepEnum.MACRO_PLACEMENT: _PLACEOPT_LEGALIZATION_READS,
    StepEnum.PREPLACE: _PLACEOPT_PREPLACE_READS,
    StepEnum.PLACEMENT: _PLACEOPT_PLACEMENT_READS,
    StepEnum.DIFF_SIZING: _PLACEOPT_PLACEMENT_READS,
    SkippableStepEnum.DIFF_OPT: _PLACEOPT_PLACEMENT_READS,
    StepEnum.CTS: (
        ConfigRead("db"),
        ConfigRead("cts"),
        ConfigRead("sizer"),
        ConfigRead("sta", ("liberty",)),
        ConfigRead("routing", ("RT", "-bottom_routing_layer")),
        ConfigRead("routing", ("RT", "-top_routing_layer")),
    ),
    StepEnum.LEGALIZATION: _PLACEOPT_LEGALIZATION_READS,
    SkippableStepEnum.TIMING_OPT: _PLACEOPT_ROUTING_READS,
    StepEnum.ROUTING: _PLACEOPT_ROUTING_READS,
}

#: LEC reads no workspace config (``ToolModule``).
KEPLER_FORMAL_READS: dict[str, tuple[ConfigRead, ...]] = {}

#: KLayout steps read PDK decks/scripts and optional step parameters.
KLAYOUT_READS: dict[str, tuple[ConfigRead, ...]] = {
    "chip_finish": (
        ConfigRead("floorplan", ("io_placer", "mode")),
        ConfigRead("floorplan", ("io_placer", "io_cell", "definition_file_path")),
        ConfigRead("floorplan", ("io_placer", "io_cell", "definition")),
        ConfigRead("floorplan", ("io_placer", "io_cell", "bond_pad")),
    ),
}

#: The workspace configs synthesis reads (``ToolModule``): extra Liberty files.
YOSYS_READS: dict[str, tuple[ConfigRead, ...]] = {
    StepEnum.SYNTHESIS: (ConfigRead("db", ("INPUT", "lib_path")),),
}

_READS: dict[str, dict[str, tuple[ConfigRead, ...]]] = {
    ToolName.ECC: ECC_READS,
    ToolName.DREAMPLACE: DREAMPLACE_READS,
    ToolName.SIZER: SIZER_READS,
    ToolName.PLACEOPT: PLACEOPT_READS,
    ToolName.KEPLER_FORMAL: KEPLER_FORMAL_READS,
    ToolName.KLAYOUT: KLAYOUT_READS,
    ToolName.YOSYS: YOSYS_READS,
}


def step_config_reads(step: str, tool: str | None) -> tuple[ConfigRead, ...]:
    """Look up a built-in declaration without importing any tool package."""
    return _READS.get(tool, {}).get(step, ()) if isinstance(tool, str) else ()


def step_config_keys(step: str, tool: str | None) -> tuple[str, ...]:
    """The config keys *step* reads when *tool* runs it, in declaration order."""
    return tuple(dict.fromkeys(read.key for read in step_config_reads(step, tool)))
