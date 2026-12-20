"""Compatibility alias for ``chipcompiler.data.flow.selection``."""

import sys

from chipcompiler.data.flow import selection as _canonical
from chipcompiler.data.flow.selection import (
    BuiltStep,
    NoClockDecision,
    build_defview_flow,
    build_flow_range,
    build_rtl2gds_flow,
    build_syn_sta_flow,
    build_synthesis_lec_flow,
    filter_flow_steps,
    get_flow_builders,
    insert_flow_steps,
    inserted_step_name,
    lec_insert_anchors,
    normalize_skip_steps,
    parse_inserted_step,
    preset_flow,
    resolve_insert_steps,
    resolve_klayout_signoff,
    resolve_lec_engine,
    resolve_no_clock,
    resolve_skip_steps,
    rtl2gds_step_names,
    substitute_lec_engine,
)

__all__ = [
    "BuiltStep",
    "NoClockDecision",
    "build_defview_flow",
    "build_flow_range",
    "build_rtl2gds_flow",
    "build_syn_sta_flow",
    "build_synthesis_lec_flow",
    "filter_flow_steps",
    "get_flow_builders",
    "insert_flow_steps",
    "inserted_step_name",
    "lec_insert_anchors",
    "normalize_skip_steps",
    "parse_inserted_step",
    "preset_flow",
    "resolve_insert_steps",
    "resolve_klayout_signoff",
    "resolve_lec_engine",
    "resolve_no_clock",
    "resolve_skip_steps",
    "rtl2gds_step_names",
    "substitute_lec_engine",
]

sys.modules[__name__] = _canonical
