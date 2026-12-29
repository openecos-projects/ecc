"""Resolve external timing inputs before building the effective flow parameters."""

from collections.abc import Sequence
from typing import TYPE_CHECKING

from chipcompiler.cli.core.records import warning_record
from chipcompiler.project.inputs.timing import (
    effective_timing_input as effective_timing_input,
)
from chipcompiler.project.inputs.timing import (
    read_timing_inputs as read_timing_inputs,
)
from chipcompiler.project.inputs.timing import (
    resolve_timing_input_metadata as resolve_timing_input_metadata,
)

if TYPE_CHECKING:
    from .config import ProjectConfig

_CLOCK_KEYS = ("design.clock_port", "design.frequency_mhz")


def shadowed_clock_warnings(
    config_path: str, keys: Sequence[str], *, cfg: "ProjectConfig | None" = None
) -> list[dict]:
    """Warn when the external primary-clock declaration overrides a design key."""
    shadowed = [key for key in _CLOCK_KEYS if key in keys]
    if not shadowed:
        return []
    if cfg is None:
        from chipcompiler.cli.project.config import load_project_config

        try:
            cfg = load_project_config(config_path)
        except (OSError, ValueError):
            return []
    sdc_source = effective_timing_input(cfg)
    if sdc_source is None:
        return []
    if (
        sdc_source != cfg.design_sdc
        and read_timing_inputs(cfg.project_dir, sdc_source, ignore_errors=True) is None
    ):
        return []
    source_label = "design.sdc" if sdc_source == cfg.design_sdc else sdc_source
    return [
        warning_record(
            "timing_inputs_override_design",
            keys=shadowed,
            reason=f"{source_label} supplies the primary clock target "
            f"and frequency, overriding {', '.join(shadowed)}",
            timing_input=sdc_source,
        )
    ]


def declared_clock_warnings(cfg: "ProjectConfig | None") -> list[dict]:
    if cfg is None:
        return []
    return shadowed_clock_warnings(
        cfg.config_path, tuple(cfg._explicit_keys.union(cfg.params_overrides)), cfg=cfg
    )
