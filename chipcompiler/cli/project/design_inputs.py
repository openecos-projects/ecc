"""Compatibility exports for the original Python API."""

from chipcompiler.project.inputs import (
    _PHYSICAL_STEPS,
    ResolvedDesignInputs,
    _validate_file,
    _validate_rtl_sources,
    required_inputs_for_step,
    resolve_design_inputs,
    validate_entry_inputs,
)

__all__ = [
    "ResolvedDesignInputs",
    "_PHYSICAL_STEPS",
    "_validate_file",
    "_validate_rtl_sources",
    "required_inputs_for_step",
    "resolve_design_inputs",
    "validate_entry_inputs",
]
