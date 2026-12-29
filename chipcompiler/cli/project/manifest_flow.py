"""Compatibility exports for the original Python API."""

from chipcompiler.project.flow.manifest import (
    attach_insert_steps,
    declared_insert_steps,
    entry_flow_config,
    manifest_synthesis_lec,
)

__all__ = [
    "attach_insert_steps",
    "declared_insert_steps",
    "entry_flow_config",
    "manifest_synthesis_lec",
]
