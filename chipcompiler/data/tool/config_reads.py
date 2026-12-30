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

from chipcompiler.data.types import StepEnum, ToolName


class ConfigRead(NamedTuple):
    """A workspace config a step reads; an empty *path* reads the whole file."""

    key: str
    path: tuple[str, ...] = ()

    def overlaps(self, key: str, path: Sequence[str]) -> bool:
        """Whether a write to *key* at JSON *path* changes what this read sees."""
        shared = min(len(self.path), len(path))
        return key == self.key and tuple(path[:shared]) == self.path[:shared]


_MACRO_ROUTING_LAYERS = (
    ConfigRead("routing", ("RT", "-bottom_routing_layer")),
    ConfigRead("routing", ("RT", "-top_routing_layer")),
)

#: The workspace configs each ECC-Tools step reads (``ToolModule``).
ECC_READS: dict[str, tuple[ConfigRead, ...]] = {
    StepEnum.PRE_FLOORPLAN: (ConfigRead("db"), ConfigRead("floorplan"), *_MACRO_ROUTING_LAYERS),
    StepEnum.MACRO_PLACEMENT: (
        ConfigRead("db"),
        ConfigRead("floorplan", ("macro_placer",)),
        ConfigRead("floorplan", ("io_placer",)),
        *_MACRO_ROUTING_LAYERS,
        ConfigRead("macro_location"),
    ),
    StepEnum.POST_FLOORPLAN: (
        ConfigRead("db"),
        ConfigRead("floorplan"),
        *_MACRO_ROUTING_LAYERS,
        ConfigRead("macro_location"),
    ),
    StepEnum.PLACEMENT: (ConfigRead("db"),),
    StepEnum.CTS: (ConfigRead("db"), ConfigRead("cts")),
    StepEnum.ROUTING: (ConfigRead("db"), ConfigRead("routing")),
    StepEnum.DRC: (ConfigRead("db"), ConfigRead("drc")),
    StepEnum.ANTENNA_CHECK: (ConfigRead("db"),),
    StepEnum.FILLER: (ConfigRead("db"), ConfigRead("filler")),
    StepEnum.RCX: (ConfigRead("db"), ConfigRead("rcx")),
    StepEnum.STA: (ConfigRead("db"), ConfigRead("rcx"), ConfigRead("sta")),
    StepEnum.EMIR: (ConfigRead("db"), ConfigRead("emir")),
}

# PlaceOpt selects Liberty groups and generated SDC scenarios, not STA report settings.
_STA_SCENARIO_READS = (ConfigRead("sta", ("liberty",)), ConfigRead("sta", ("signoff",)))

_PLACEOPT_SHARED_OPT_READS: tuple[ConfigRead, ...] = (
    ConfigRead("optimization", ("vt_suffixes",)),
    ConfigRead("optimization", ("setup_stage",)),
    ConfigRead("optimization", ("hold_stage",)),
    ConfigRead("optimization", ("max_fanout",)),
    ConfigRead("optimization", ("max_utilization",)),
    *(
        ConfigRead("optimization", ("placeopt", field))
        for field in (
            "sta_backend",
            "auto_captbl",
            "early_mode",
            "allow_rc_fallback",
            "captbl",
            "early_captbl",
            "early_res_captbl",
            "late_temp_c",
            "early_temp_c",
            "dont_use",
            "hold_margin_ns",
            "max_fanout",
            "max_utilization",
        )
    ),
)

#: The workspace configs each PlaceOpt unified step reads (``ToolModule``).
PLACEOPT_READS: dict[str, tuple[ConfigRead, ...]] = {
    StepEnum.MACRO_PLACEMENT: (
        ConfigRead("db"),
        ConfigRead("placeopt"),
        ConfigRead("macro_location"),
    ),
    StepEnum.PLACEMENT: (
        ConfigRead("db"),
        ConfigRead("placeopt"),
        *_PLACEOPT_SHARED_OPT_READS,
        ConfigRead("optimization", ("placeopt", "phase2_engine")),
        ConfigRead("optimization", ("placeopt", "phase2_max_cones")),
        ConfigRead("optimization", ("placeopt", "enable_two_tier_hfn")),
        ConfigRead("optimization", ("placeopt", "cone_opt_windows")),
        ConfigRead("optimization", ("placeopt", "cone_opt_area_budget")),
        ConfigRead("rcx", ("corners",)),
        *_STA_SCENARIO_READS,
        ConfigRead("routing", ("RT", "-bottom_routing_layer")),
        ConfigRead("routing", ("RT", "-top_routing_layer")),
    ),
    StepEnum.CTS: (
        ConfigRead("db"),
        ConfigRead("cts"),
        *_PLACEOPT_SHARED_OPT_READS,
        ConfigRead("placeopt", ("gpugr_bottom_routing_layer",)),
        ConfigRead("placeopt", ("gpugr_top_routing_layer",)),
        ConfigRead("routing", ("RT", "-bottom_routing_layer")),
        ConfigRead("routing", ("RT", "-top_routing_layer")),
        ConfigRead("rcx", ("corners",)),
        *_STA_SCENARIO_READS,
    ),
    StepEnum.ROUTING: (
        ConfigRead("db"),
        ConfigRead("routing"),
        *_PLACEOPT_SHARED_OPT_READS,
        ConfigRead("placeopt", ("gpugr_bottom_routing_layer",)),
        ConfigRead("placeopt", ("gpugr_top_routing_layer",)),
        ConfigRead("optimization", ("placeopt", "dr_mode")),
        ConfigRead("optimization", ("placeopt", "enable_wcl_setup_guard")),
        ConfigRead("rcx", ("corners",)),
        *_STA_SCENARIO_READS,
    ),
}

# DreamPlace's native timer also reads the STA section.
_DREAMPLACE_TIMING_READS = (
    ConfigRead("dreamplace"),
    ConfigRead("sta", ("STA",)),
    *_STA_SCENARIO_READS,
)

#: Read-only fallback config reads for historical workspaces created by legacy tools.
_LEGACY_READS: dict[str, dict[str, tuple[ConfigRead, ...]]] = {
    "dreamplace": {
        StepEnum.MACRO_PLACEMENT: (ConfigRead("dreamplace"), ConfigRead("macro_location")),
        StepEnum.PLACEMENT: _DREAMPLACE_TIMING_READS,
        "diff_opt": _DREAMPLACE_TIMING_READS,
        "diff_sizing": _DREAMPLACE_TIMING_READS,
        "legalization": (ConfigRead("dreamplace"),),
    },
    "sizer": {
        "preplace": (
            ConfigRead("db"),
            ConfigRead("sizer", ("vt_suffixes",)),
            ConfigRead("routing", ("RT", "-bottom_routing_layer")),
            ConfigRead("routing", ("RT", "-top_routing_layer")),
        ),
        "timing_optimization": (
            ConfigRead("db"),
            ConfigRead("sizer"),
            ConfigRead("sta", ("liberty",)),
            ConfigRead("routing", ("RT", "-bottom_routing_layer")),
            ConfigRead("routing", ("RT", "-top_routing_layer")),
            ConfigRead("dreamplace"),
        ),
    },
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
    ToolName.PLACEOPT: PLACEOPT_READS,
    ToolName.KEPLER_FORMAL: KEPLER_FORMAL_READS,
    ToolName.KLAYOUT: KLAYOUT_READS,
    ToolName.YOSYS: YOSYS_READS,
}


def step_config_reads(step: str, tool: str | None) -> tuple[ConfigRead, ...]:
    """Look up a built-in declaration without importing any tool package."""
    if not isinstance(tool, str):
        return ()
    reads = _READS.get(tool)
    if reads is None:
        reads = _LEGACY_READS.get(tool, {})
    return reads.get(step, ())


def step_config_keys(step: str, tool: str | None) -> tuple[str, ...]:
    """The config keys *step* reads when *tool* runs it, in declaration order."""
    return tuple(dict.fromkeys(read.key for read in step_config_reads(step, tool)))
