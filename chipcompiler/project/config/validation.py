"""Validate declarations against project policy and the supplied placement profile."""

import os
from collections.abc import Callable, Mapping
from math import isfinite

from chipcompiler.project.config import (
    FREQUENCY_ERROR,
    FREQUENCY_TYPE_ERROR,
    SUPPORTED_PDK_NAMES,
    ProjectConfig,
    ProjectNoClockDecisionResolver,
    _max_parallel_steps_problem,
    _resolve_pdk_root,
    resolve_pdk_overrides,
)


def _supported_flow_presets() -> set[str]:
    from chipcompiler import rtl2gds as rtl2gds_api

    return set(rtl2gds_api.get_flow_builders())


def validate_project_config(
    cfg: ProjectConfig,
    *,
    validate_pdk: Callable[[str, str, dict], str | None],
    resolve_placement: Callable[[ProjectConfig, Mapping[str, object]], dict],
    validate_timing_input: bool = True,
    validate_pdk_contents: bool = True,
    cli_overrides: dict[str, object] | None = None,
) -> list[str]:
    if cfg._toml_error:
        return [f"malformed ecc.toml: {cfg._toml_error}"]

    project_timing_fields = {"design.sdc", "design.clock_port", "design.frequency_mhz"}
    errors = [
        *cfg._declaration_errors,
        *(
            problem
            for key, problem in cfg._field_type_errors.items()
            if validate_timing_input or key not in project_timing_fields
        ),
    ]

    for pe in cfg._pdk_config_errors:
        errors.append(f"invalid PDK configuration: {pe}")

    for pe in cfg._param_errors:
        errors.append(f"invalid params: {pe}")

    if validate_timing_input and (cfg.params_overrides or cli_overrides):
        from chipcompiler.project.config.parameters import placement_overrides

        overrides = (cfg.params_overrides or {}) | (cli_overrides or {})
        if placement_overrides(overrides):
            try:
                resolve_placement(cfg, overrides)
            except (OSError, ValueError) as exc:
                errors.append(f"invalid params: placement: {exc}")

    if not cfg.design_name:
        errors.append("design.name is required")
    if not cfg.design_top:
        errors.append("design.top is required")

    try:
        no_clock = ProjectNoClockDecisionResolver(cfg).resolve()
    except ValueError as exc:
        no_clock = None
        errors.append(str(exc))

    if validate_timing_input:
        if cfg._timing_input_error:
            # Grouped timing-input semantics stay unchanged: a configured
            # file must still contain a valid uncommented primary clock.
            errors.append(cfg._timing_input_error)
        else:
            clock_retained = isinstance(cfg.design_clock_port, str) and bool(
                cfg.design_clock_port.strip()
            )
            requires_timing = clock_retained or no_clock is None or not no_clock.enabled
            if requires_timing and not clock_retained:
                errors.append("design.clock_port is required")
            if (
                requires_timing
                and FREQUENCY_TYPE_ERROR not in errors
                and FREQUENCY_ERROR not in errors
                and (not isfinite(cfg.design_frequency_mhz) or cfg.design_frequency_mhz <= 0)
            ):
                errors.append(FREQUENCY_ERROR)
    if not cfg.pdk_name:
        errors.append("pdk.name is required")
    elif cfg.pdk_name not in SUPPORTED_PDK_NAMES:
        errors.append(f"unsupported pdk.name: {cfg.pdk_name}")

    pdk_root = _resolve_pdk_root(cfg)
    if pdk_root:
        if not os.path.isdir(pdk_root):
            errors.append(f"pdk.root is not a directory: {cfg.pdk_root or '$(env)'}")
        elif validate_pdk_contents:
            pdk_err = validate_pdk(cfg.pdk_name, pdk_root, resolve_pdk_overrides(cfg))
            if pdk_err:
                errors.append(pdk_err)
    else:
        errors.append("pdk.root is required")

    if not cfg.flow_preset:
        errors.append("flow.preset is required")
    elif cfg.flow_preset not in _supported_flow_presets():
        errors.append(f"unsupported flow.preset: {cfg.flow_preset}")

    no_clock_enabled = no_clock is not None and no_clock.enabled
    if (
        cfg._explicit_keys & {"flow.skip_steps", "flow.no_clock", "flow.klayout_signoff"}
        or no_clock_enabled
    ):
        from chipcompiler.project.flow.selection import effective_skip_steps

        try:
            effective_skip_steps(cfg, None)
        except ValueError as exc:
            if str(exc) not in errors:
                errors.append(str(exc))

    if "flow.insert_steps" in cfg._explicit_keys:
        from chipcompiler.rtl2gds import resolve_insert_steps

        try:
            resolve_insert_steps({"insert_steps": cfg.flow_insert_steps})
        except ValueError as exc:
            errors.append(str(exc))

    if (
        cfg._explicit_keys
        & {"flow.skip_steps", "flow.insert_steps", "flow.no_clock", "flow.klayout_signoff"}
        or no_clock_enabled
    ):
        from chipcompiler.project.flow.selection import selection_errors

        errors.extend(error for error in selection_errors(cfg, None) if error not in errors)

    if "flow.lec_engine" in cfg._explicit_keys:
        from chipcompiler.rtl2gds import resolve_lec_engine

        try:
            resolve_lec_engine({"lec_engine": cfg.flow_lec_engine})
        except ValueError as exc:
            errors.append(str(exc))

    if "flow.max_parallel_steps" in cfg._explicit_keys:
        problem = _max_parallel_steps_problem(cfg.flow_max_parallel_steps)
        if problem:
            errors.append(problem)

    errors.extend(cfg._flow_config_errors)

    return errors
