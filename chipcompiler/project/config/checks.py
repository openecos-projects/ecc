"""Validate an effective project and the inputs for its selected flow."""

import os
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Protocol

from chipcompiler.project.config.effective import flow_config_selects_steps
from chipcompiler.project.config.model import ProjectConfig


class ProjectValidator(Protocol):
    def __call__(
        self,
        cfg: ProjectConfig,
        *,
        validate_timing_input: bool,
        validate_pdk_contents: bool,
        cli_overrides: dict[str, object] | None,
    ) -> list[str]: ...


def validate_effective(
    ctx,
    cfg,
    *,
    validate_project_config: ProjectValidator,
    fresh: bool,
    flow_config,
    cli_overrides=None,
    validate_timing_input: bool = True,
    validate_pdk_contents: bool = True,
) -> list[str]:
    """Validate the effective config for a manifest-backed project.

    Relaxations vs legacy projects: [flow] is optional when a target can be
    derived (workspace config for existing runs, entry range for declared
    creation); a multi-entry rtl list is allowed (materialized at
    creation) with every source validated. A fresh run without any
    derivable flow target is an error — before any mutation.

    Existing runs disable project timing-input validation because they use
    frozen workspace inputs. Inspection and fresh creation still validate it.
    """
    from chipcompiler.project.flow import selection as flow_selection

    errors = validate_project_config(
        cfg,
        validate_timing_input=validate_timing_input,
        validate_pdk_contents=validate_pdk_contents,
        cli_overrides=cli_overrides if fresh else None,
    )
    # validate_project_config checks the ecc.toml policy on the preset; the
    # run's own flow config (a range or a project.json policy) is checked here.
    if isinstance(flow_config, dict):
        errors.extend(
            error
            for error in flow_selection.selection_errors(cfg, flow_config)
            if error not in errors
        )
    if fresh:
        from chipcompiler.project.inputs import validate_entry_inputs

        errors.extend(validate_entry_inputs(cfg, flow_selection.entry_step(cfg, flow_config)))
    if validate_timing_input:
        errors.extend(_frequency_override_errors(cfg, cli_overrides))
    if ctx.project_state == "manifest":
        # The [flow] relaxation covers an ABSENT preset only (the target is
        # derivable elsewhere); an explicitly empty preset stays an error.
        flow_relaxed = "flow.preset" not in cfg._explicit_keys
        errors = [
            err
            for err in errors
            if not (err == "flow.preset is required" and flow_relaxed)
            and not err.startswith("design.rtl must have exactly one entry")
        ]
        # validate_project_config checks the first source only for a
        # single-entry list; the relaxed multi-source case checks every
        # declared source here.
        sources = cfg.design_rtl if len(cfg.design_rtl) > 1 else cfg.design_rtl[1:]
        for entry in sources:
            errors.extend(_validate_rtl_source(cfg.project_dir, entry))
        if fresh and not cfg.flow_preset and not flow_config_selects_steps(flow_config):
            errors.append(
                "no flow target: set flow.preset in ecc.toml or declare the workspace's "
                "start/end range in project.json"
            )
        errors.extend(_manifest_frequency_errors(cfg, cli_overrides))
    return errors


def emir_file_remediation(value: object) -> str | None:
    """Check the effective configuration before a fresh run or a rerun."""
    from chipcompiler.data.config_params.emir import technology_file_problem

    if problem := technology_file_problem(value):
        return (
            f"{problem} Run `ecc param set emir.technology_file_path /path/to/process.tech`"
            " and add `--workspace NAME` for an existing workspace."
        )
    return None


def project_emir_remediation(
    enabled_steps: Collection[str],
    cfg: ProjectConfig,
    overrides: Mapping[str, object] | None = None,
) -> str | None:
    if "emir" not in enabled_steps:
        return None
    from chipcompiler.data.workspace.tool_configs import tool_config
    from chipcompiler.project.config.parameters import project_parameter_pdk
    from chipcompiler.utility import JsonReadError

    key = "emir.technology_file_path"
    for layer in (overrides or {}, cfg.params_overrides):
        if key in layer:
            return emir_file_remediation(layer[key])
    try:
        pdk = project_parameter_pdk(cfg)
        assert pdk is not None
        configs = Path(__file__).resolve().parents[2] / "tools/ecc/configs"
        baseline = tool_config(configs, "emir_ecc.json", pdk)
    except (JsonReadError, OSError, ValueError) as exc:
        return f"Cannot read EMIR configuration: {exc}"
    return emir_file_remediation(baseline.get("technology_file_path"))


def _frequency_override_errors(
    cfg: "ProjectConfig", cli_overrides: Mapping[str, object] | None
) -> list[str]:
    """Check the winning TOML or CLI frequency override against the external primary clock."""
    overrides = {**cfg.params_overrides, **(cli_overrides or {})}
    if "design.frequency_mhz" not in overrides:
        return []
    from chipcompiler.data.workspace.sdc_inputs import validate_frequency_edit
    from chipcompiler.project.inputs.timing import effective_timing_input, read_timing_inputs

    sdc_source = effective_timing_input(cfg, cli_overrides)
    if sdc_source is None:
        return []
    try:
        inputs = read_timing_inputs(cfg.project_dir, sdc_source, ignore_errors=False)
        if inputs is None:
            return []
        validate_frequency_edit(
            inputs.parameters(), "design.frequency_mhz", overrides["design.frequency_mhz"]
        )
    except ValueError as exc:
        return [str(exc)]
    return []


def _manifest_frequency_errors(
    cfg: "ProjectConfig", cli_overrides: Mapping[str, object] | None
) -> list[str]:
    """Registry range errors for a clock frequency that came from the manifest.

    The frequency is the one registry-validated value the manifest still
    supplies; an ecc.toml ``[design]``/``[params]`` value, a ``--set`` value
    or a validated timing-input file takes over the key and is validated there.
    """
    from chipcompiler.params import lookup_schema, validate_value
    from chipcompiler.project.config import ProjectNoClockDecisionResolver

    try:
        no_clock = ProjectNoClockDecisionResolver(cfg).resolve()
    except ValueError:
        return []
    clock_retained = isinstance(cfg.design_clock_port, str) and bool(cfg.design_clock_port.strip())
    if no_clock.enabled and not clock_retained:
        return []

    key = "design.frequency_mhz"
    overridden = (
        key in cfg._explicit_keys
        or key in (cfg.params_overrides or {})
        or key in (cli_overrides or {})
        or (cfg.design_sdc and not cfg._timing_input_error)
    )
    schema = lookup_schema(key)
    if overridden or schema is None or not cfg.design_frequency_mhz:
        return []
    return [f"project.json: {error}" for error in validate_value(cfg.design_frequency_mhz, schema)]


def _validate_rtl_source(project_dir: str, entry: str) -> list[str]:
    """Existence/shape validation for one RTL source beyond the first."""
    from chipcompiler.project.config import _resolve_path
    from chipcompiler.utility.filelist import FILELIST_SUFFIXES, RTL_SUFFIXES

    path = _resolve_path(project_dir, entry)
    if not os.path.exists(path):
        return [f"rtl path does not exist: {entry}"]
    if os.path.isdir(path):
        return [f"rtl path must be a file, not a directory: {entry}"]
    suffix = os.path.splitext(path)[1].lower()
    if suffix in FILELIST_SUFFIXES:
        from chipcompiler.utility.filelist import validate_filelist

        try:
            _, missing = validate_filelist(path)
            if missing:
                return [f"filelist references missing files: {', '.join(missing)}"]
        except (ValueError, OSError) as exc:
            return [f"invalid filelist {entry}: {exc}"]
    elif suffix not in RTL_SUFFIXES:
        return [f"unsupported rtl source suffix: {entry}"]
    return []
