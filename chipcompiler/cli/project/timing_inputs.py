"""Resolve external timing inputs before building the effective flow parameters."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from chipcompiler.cli.core.records import warning_record

if TYPE_CHECKING:
    from .config import ProjectConfig

_CLOCK_KEYS = ("design.clock_port", "design.frequency_mhz")


def resolve_timing_input_metadata(cfg: "ProjectConfig", *, root_fd: int | None = None) -> None:
    import os

    from chipcompiler.data.workspace.sdc_inputs import SdcInputs

    from .config import _resolve_path

    cfg._timing_input_error = None
    if not cfg.design_sdc:
        return
    try:
        expanded = os.path.expandvars(os.path.expanduser(cfg.design_sdc))
        rel_in_project: str | None = None
        if root_fd is not None:
            if not os.path.isabs(expanded):
                rel_in_project = expanded
            elif cfg.project_dir:
                proj_prefix = (
                    os.path.normpath(os.path.abspath(cfg.project_dir)).rstrip(os.sep) + os.sep
                )
                if expanded.startswith(proj_prefix):
                    rel_in_project = expanded[len(proj_prefix) :].lstrip(os.sep) or "."
        if root_fd is not None and rel_in_project is not None:
            sdc_fd = os.open(rel_in_project, os.O_RDONLY, dir_fd=root_fd)
            with os.fdopen(sdc_fd, "rb") as handle:
                raw_sdc = handle.read()
            inputs = SdcInputs.from_bytes(raw_sdc, _resolve_path(cfg.project_dir, cfg.design_sdc))
        else:
            inputs = SdcInputs.from_file(_resolve_path(cfg.project_dir, cfg.design_sdc))
    except (OSError, ValueError) as exc:
        cfg._timing_input_error = str(exc)
        return
    clock = inputs.primary_clock()
    cfg.design_clock_port = clock.target
    cfg.design_frequency_mhz = clock.frequency_mhz
    # The valid external primary clock supersedes the raw [design] material.
    cfg._clock_material = clock.target


def effective_timing_input(
    cfg: "ProjectConfig", cli_overrides: Mapping[str, object] | None = None
) -> str | None:
    """The timing-input path workspace creation will freeze, or None when absent/invalid.

    Matches workspace creation precedence by key presence: ``design.sdc`` first,
    then ``--set pdk.sdc``, then ``[params.pdk] sdc``, then ``[pdk.overrides] sdc``.
    An explicit empty override stops fallback to lower-priority layers.
    """
    if cfg.design_sdc:
        return None if cfg._timing_input_error is not None else cfg.design_sdc
    for mapping, key in (
        (cli_overrides, "pdk.sdc"),
        (cfg.params_overrides, "pdk.sdc"),
        (cfg.pdk_overrides, "sdc"),
    ):
        if mapping is not None and key in mapping:
            candidate = mapping[key]
            return candidate if isinstance(candidate, str) and candidate else None
    return None


def read_timing_inputs(project_dir: str, sdc_source: str, *, ignore_errors: bool = False):
    """Read an external timing input, skipping missing files and ECC-generated SDCs."""
    from pathlib import Path

    from chipcompiler.cli.project.config import _resolve_path
    from chipcompiler.data.workspace.sdc import is_generated_sdc
    from chipcompiler.data.workspace.sdc_inputs import SdcInputs

    resolved = Path(_resolve_path(project_dir, sdc_source))
    try:
        if not resolved.is_file() or is_generated_sdc(resolved):
            return None
        return SdcInputs.from_file(resolved)
    except OSError:
        return None
    except ValueError:
        if ignore_errors:
            return None
        raise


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
