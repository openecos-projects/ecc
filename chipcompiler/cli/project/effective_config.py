"""Convert project resolution failures to CLI records and supply placement validation."""

from typing import Any

from chipcompiler.cli.core.records import error_record, warning_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project import config
from chipcompiler.project.config import ProjectConfig, checks, effective
from chipcompiler.project.config.checks import (
    _frequency_override_errors,
    _manifest_frequency_errors,
    _validate_rtl_source,
)
from chipcompiler.project.config.effective import (
    ConfigResolutionError,
    _assembled_frequency,
    _attach_flow_key,
    _attach_lec_engine,
    _attach_no_clock,
    _attach_skip_steps,
    _env_resolved_pdk_root,
    _manifest_only_config,
    _normalize_path,
    _normalized_sources,
    _resolve_entry,
    _source_origin_def,
    _source_path,
    _source_rtl,
    attach_project_no_clock,
    declared_lec_engine,
    declared_skip_steps,
    fill_missing_from_base,
    flow_config_selects_steps,
    layer_divergences,
    skip_steps_shadow_warning,
)

__all__ = [
    "validate_effective",
    "resolve_effective_config",
    "cli_divergence_warning",
    "ConfigResolutionError",
    "_assembled_frequency",
    "_attach_flow_key",
    "_attach_lec_engine",
    "_attach_no_clock",
    "_attach_skip_steps",
    "_env_resolved_pdk_root",
    "_frequency_override_errors",
    "_manifest_frequency_errors",
    "_manifest_only_config",
    "_normalize_path",
    "_normalized_sources",
    "_resolve_entry",
    "_source_origin_def",
    "_source_path",
    "_source_rtl",
    "_validate_rtl_source",
    "attach_project_no_clock",
    "declared_lec_engine",
    "declared_skip_steps",
    "fill_missing_from_base",
    "flow_config_selects_steps",
    "layer_divergences",
    "skip_steps_shadow_warning",
]


def resolve_effective_config(
    ctx: CommandContext, run_name: str | None, cfg: ProjectConfig | None
) -> CommandResult | tuple[ProjectConfig, dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        return effective.resolve_effective_config(
            ctx.project_dir,
            run_name,
            cfg,
            blocking=not getattr(ctx, "no_wait", False),
            config_error=getattr(ctx, "config_error", None),
            can_reload=config.load_project_config is config._CANONICAL_LOAD_PROJECT_CONFIG,
        )
    except effective.ConfigResolutionError as exc:
        return CommandResult.err([error_record(exc.code, reason=str(exc))])


def validate_effective(
    ctx,
    cfg,
    *,
    fresh: bool,
    flow_config,
    cli_overrides=None,
    validate_timing_input: bool = True,
    validate_pdk_contents: bool = True,
) -> list[str]:
    return checks.validate_effective(
        ctx,
        cfg,
        validate_project_config=config.validate_project_config,
        fresh=fresh,
        flow_config=flow_config,
        cli_overrides=cli_overrides,
        validate_timing_input=validate_timing_input,
        validate_pdk_contents=validate_pdk_contents,
    )


def _backend_leaf_keys(schema) -> tuple[str, ...]:
    """The flattened backend key names a schema's maps_to target produces."""
    maps_to = schema.maps_to
    # Direct config/PDK parameters are applied through their explicit target
    # and intentionally have no legacy backend projection.
    if maps_to is None:
        return ()
    if isinstance(maps_to, str):
        return (maps_to,)
    return tuple(".".join((subtree, leaf)) for subtree, leaf in maps_to.items())


def _diverging_lower_keys(overrides: dict, resolve_lower) -> tuple[list[str], set[str]]:
    """Per-schema divergences between *overrides* and the layer
    *resolve_lower* supplies.

    *resolve_lower(key)* returns ``(lower_value, present)`` for an override
    key (step-qualified for a step value, ``placement:place.x``): an absent
    lower value cannot diverge, a type-invalid one counts as divergent, and
    a coerced-equal one does not ("false" vs false). Returns (diverging
    backend leaf keys, leaf keys the per-schema pass covered).
    """
    from chipcompiler.data.step_parameters import split_step_key
    from chipcompiler.params import lookup_schema, validate_schema_type

    diverging: list[str] = []
    compared: set[str] = set()
    for dotted, override_value in overrides.items():
        schema = lookup_schema(split_step_key(dotted)[1])
        if schema is None:
            continue
        leaf_keys = _backend_leaf_keys(schema)
        compared.update(leaf_keys)
        lower_value, present = resolve_lower(dotted)
        if not present:
            continue
        coerced, type_err = validate_schema_type(lower_value, schema)
        if type_err or coerced != override_value:
            # Direct config/PDK parameters have no backend leaf key. Keep the
            # warning useful by identifying the canonical parameter instead
            # of silently dropping the divergence or inventing a key.
            diverging.extend(leaf_keys or [dotted])
    return diverging, compared


def cli_divergence_warning(cfg, cli_overrides: dict) -> dict | None:
    """The config_layer_diverged warning for --set values overriding a
    DIFFERENT lower-layer value (ecc.toml [params], then an explicit
    [design] frequency).

    Registry-backed keys compare per schema with type normalization: a
    same-valued differently-typed one ("false" vs false) does not warn.
    Non-registry keys keep the generic flatten comparison, skipping keys
    the per-schema pass covered.
    """
    if not cli_overrides:
        return None
    from chipcompiler.params import build_backend_overrides, resolve_parameters
    from chipcompiler.project.config.parameters import project_parameter_pdk

    explicit = getattr(cfg, "_explicit_keys", frozenset())
    params_overrides = cfg.params_overrides or {}

    def resolve_lower(key):
        if key in params_overrides:
            return params_overrides[key], True
        if key == "design.frequency_mhz" and "design.frequency_mhz" in explicit:
            return cfg.design_frequency_mhz, True
        return None, False

    diverging, compared = _diverging_lower_keys(cli_overrides, resolve_lower)

    pdk = project_parameter_pdk(cfg)
    lower: dict = {}
    if params_overrides:
        resolved_toml, _ = resolve_parameters(toml_overrides=params_overrides, pdk=pdk)
        lower.update(_flatten(build_backend_overrides(resolved_toml)))
    resolved_cli, _ = resolve_parameters(cli_overrides=cli_overrides, pdk=pdk)
    for key, value in _flatten(build_backend_overrides(resolved_cli)):
        if key not in compared and key in lower and lower[key] != value:
            diverging.append(key)
    if not diverging:
        return None
    return warning_record(
        "config_layer_diverged",
        keys=diverging,
        reason="--set values override different lower-layer values",
    )


def _flatten(data, prefix=()):
    for key, value in (data or {}).items():
        if isinstance(value, dict):
            yield from _flatten(value, (*prefix, key))
        else:
            yield ".".join((*prefix, key)), value
