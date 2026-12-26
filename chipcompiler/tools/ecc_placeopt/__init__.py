"""Standalone C++20 ecc-placeopt tool module for ECC physical optimization."""

from __future__ import annotations

from chipcompiler.data import SkippableStepEnum, StepEnum, ToolName
from chipcompiler.data.step_config_reads import ConfigRead

from .builder import (
    PlaceOptModeSpec,
    PlaceOptSubFlow,
    build_placeopt_argv,
    build_step,
    build_step_config,
    build_step_space,
    deferred_step,
    placeopt_cmd_manifest_path,
    placeopt_dp_config_path,
    placeopt_macro_ppa_path,
    placeopt_staging_def,
    placeopt_staging_verilog,
    placeopt_telemetry_path,
    prepare_native_dreamplace_config,
    resolve_placeopt_mode,
    resolve_step_mode,
    step_shape,
)
from .checklist import PlaceOptChecklist
from .metrics import (
    PlaceOptStageTelemetry,
    PlaceOptTelemetry,
    build_step_metrics,
    parse_telemetry_json,
)
from .runner import run_step
from .utility import (
    ECC_PLACEOPT_BINARY_ENV,
    ECC_PLACEOPT_ROOT_ENV,
    PlaceOptVersion,
    find_placeopt_root,
    get_placeopt_command,
    get_placeopt_not_found_error,
    get_placeopt_runtime,
    is_eda_exist,
    parse_placeopt_version,
    query_placeopt_version,
)

_UNIFIED_READS = (
    ConfigRead("db"),
    ConfigRead("dreamplace"),
    ConfigRead("sizer"),
    ConfigRead("cts"),
    ConfigRead("routing"),
    ConfigRead("sta", ("liberty",)),
)
_PREPLACE_READS = (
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
_PLACEMENT_READS = (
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
_LEGALIZATION_READS = (
    ConfigRead("db"),
    ConfigRead("dreamplace"),
)
_TIMING_OPT_READS = (
    ConfigRead("db"),
    ConfigRead("sizer"),
    ConfigRead("sta", ("liberty",)),
    ConfigRead("routing"),
)

STEP_CONFIG_READS = {
    ToolName.PLACEOPT.value: _UNIFIED_READS,
    StepEnum.MACRO_PLACEMENT: _LEGALIZATION_READS,
    StepEnum.PREPLACE: _PREPLACE_READS,
    StepEnum.PLACEMENT: _PLACEMENT_READS,
    StepEnum.DIFF_SIZING: _PLACEMENT_READS,
    SkippableStepEnum.DIFF_OPT: _PLACEMENT_READS,
    StepEnum.CTS: (
        ConfigRead("db"),
        ConfigRead("cts"),
        ConfigRead("sizer"),
        ConfigRead("sta", ("liberty",)),
        ConfigRead("routing", ("RT", "-bottom_routing_layer")),
        ConfigRead("routing", ("RT", "-top_routing_layer")),
    ),
    StepEnum.LEGALIZATION: _LEGALIZATION_READS,
    SkippableStepEnum.TIMING_OPT: _TIMING_OPT_READS,
    StepEnum.ROUTING: _TIMING_OPT_READS,
}

__all__ = [
    "ECC_PLACEOPT_BINARY_ENV",
    "ECC_PLACEOPT_ROOT_ENV",
    "PlaceOptChecklist",
    "PlaceOptModeSpec",
    "PlaceOptStageTelemetry",
    "PlaceOptSubFlow",
    "PlaceOptTelemetry",
    "PlaceOptVersion",
    "STEP_CONFIG_READS",
    "build_placeopt_argv",
    "build_step",
    "build_step_config",
    "build_step_metrics",
    "build_step_space",
    "deferred_step",
    "find_placeopt_root",
    "get_placeopt_command",
    "get_placeopt_not_found_error",
    "get_placeopt_runtime",
    "is_eda_exist",
    "parse_placeopt_version",
    "parse_telemetry_json",
    "placeopt_cmd_manifest_path",
    "placeopt_dp_config_path",
    "placeopt_macro_ppa_path",
    "placeopt_staging_def",
    "placeopt_staging_verilog",
    "placeopt_telemetry_path",
    "prepare_native_dreamplace_config",
    "query_placeopt_version",
    "resolve_placeopt_mode",
    "resolve_step_mode",
    "run_step",
    "step_shape",
]
