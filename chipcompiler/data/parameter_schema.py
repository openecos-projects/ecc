"""Canonical public parameter catalog and schema operations.

The catalog is shared by the headless Engine, CLI, and Studio adapter. CLI
specific PDK path validation remains in ``chipcompiler.cli.project.params``.
"""

from copy import deepcopy
from dataclasses import dataclass

from chipcompiler.data.config_params import CONFIG_PARAM_SCHEMAS
from chipcompiler.data.config_params.common import ConfigTarget, ParamSchema, PdkVariant
from chipcompiler.data.config_params.floorplan import CORE_MARGIN, floorplan_mode_defaults
from chipcompiler.data.config_params.klayout import SCHEMAS as KLAYOUT_SCHEMAS
from chipcompiler.data.config_params.macro import SCHEMAS as MACRO_SCHEMAS
from chipcompiler.data.config_params.scope import (
    STEP_TABLE,
    ParameterStepError,
    check_parameter_step,
    is_step_scoped,
    split_step_key,
    step_key,
)
from chipcompiler.data.flow.controls import (
    CLOCK_TREE_DEFAULT,
    DEFAULT_MODE,
    GEOMETRY_MODES,
    MODE_PARAM,
    SNAPSHOT_ALIAS,
    normalize_geometry_layer,
)
from chipcompiler.data.parameter_values import (
    parse_value as parse_value,
)
from chipcompiler.data.parameter_values import (
    validate_schema_type as validate_schema_type,
)
from chipcompiler.data.parameter_values import (
    validate_value as validate_value,
)
from chipcompiler.data.pdk import PDK

# Allowed ABC/Yosys strategies matching yosys_synthesis.tcl script tables.
DEFAULT_SYNTHESIS_STRATEGY = "DELAY 4"
SYNTHESIS_STRATEGY_CHOICES: tuple[str, ...] = (
    *(f"DELAY {i}" for i in range(14)),
    *(f"AREA {i}" for i in range(13)),
    *(f"BALANCE {i}" for i in range(8)),
)

_SEMANTIC_PARAM_REGISTRY: tuple[ParamSchema, ...] = (
    ParamSchema(
        "design.frequency_mhz",
        "design",
        "frequency_mhz",
        "float",
        100.0,
        "synthesis",
        "Target clock frequency in MHz",
        "frequency_max",
        range=(1e-6, 10000.0),
        unit="MHz",
        example="200.0",
    ),
    ParamSchema(
        "floorplan.core_util",
        "floorplan",
        "core_util",
        "float",
        0.4,
        "pre_floorplan",
        "Core utilization ratio",
        {"core": "utilitization"},
        range=(0.01, 1.0),
        example="0.45",
        config_target=ConfigTarget("floorplan", ("die_builder", "die_util", "utilization")),
        pdk_variants={"sg13g2": PdkVariant(0.65)},
        quality_topics=("capacity",),
    ),
    CORE_MARGIN,
    ParamSchema(
        "floorplan.aspect_ratio",
        "floorplan",
        "aspect_ratio",
        "float",
        1.0,
        "pre_floorplan",
        "Core aspect ratio (width/height)",
        {"core": "aspect_ratio"},
        range=(0.1, 10.0),
        example="1.0",
        config_target=ConfigTarget("floorplan", ("die_builder", "die_util", "aspect_ratio")),
        quality_topics=("capacity",),
    ),
    ParamSchema(
        "cts.max_fanout",
        "cts",
        "max_fanout",
        "int",
        32,
        "cts",
        "Maximum fanout for clock tree synthesis",
        range=(1, 200),
        example="16",
        config_target=ConfigTarget("cts", ("max_fanout",)),
        fork=True,
        quality_topics=("drv",),
    ),
    ParamSchema(
        "place.target_density",
        "place",
        "target_density",
        "float",
        0.4,
        "placement",
        "Target placement density",
        range=(0.1, 1.0),
        example="0.65",
        config_target=ConfigTarget("placeopt", ("target_density",)),
        pdk_variants={"sg13g2": PdkVariant(0.65)},
        fork=True,
        step_scoped=True,
        quality_topics=("capacity",),
    ),
    ParamSchema(
        "place.cell_padding_sites",
        "place",
        "cell_padding_sites",
        "int",
        1,
        "placement",
        "Horizontal cell padding in placement site widths",
        range=(0, 64),
        example="2",
        config_target=ConfigTarget("placeopt", ("cell_padding_sites",)),
        pdk_variants={"sg13g2": PdkVariant(0)},
        fork=True,
        step_scoped=True,
        quality_topics=("capacity",),
    ),
    ParamSchema(
        "route.bottom_layer",
        "route",
        "bottom_layer",
        "str",
        "",
        "placement,routing",
        "Bottom routing layer",
        None,
        example="MET2",
        config_target=ConfigTarget("routing", ("RT", "-bottom_routing_layer")),
        extra_config_targets=(
            ConfigTarget("db", ("LayerSettings", "routing_layer_1st")),
            ConfigTarget("placeopt", ("gpugr_bottom_routing_layer",)),
        ),
        pdk_variants={
            "sg13g2": PdkVariant("Metal2", ("Metal1", "Metal2", "Metal3", "Metal4", "Metal5"))
        },
        fork=True,
        quality_topics=("routing",),
    ),
    ParamSchema(
        "route.top_layer",
        "route",
        "top_layer",
        "str",
        "",
        "placement,routing",
        "Top routing layer",
        None,
        example="MET5",
        config_target=ConfigTarget("routing", ("RT", "-top_routing_layer")),
        extra_config_targets=(ConfigTarget("placeopt", ("gpugr_top_routing_layer",)),),
        pdk_variants={"sg13g2": PdkVariant("Metal5", ("Metal2", "Metal3", "Metal4", "Metal5"))},
        fork=True,
        quality_topics=("routing",),
    ),
    ParamSchema(
        "sta.max_paths",
        "sta",
        "max_paths",
        "int",
        1000,
        "sta",
        "Maximum number of paths in each STA timing report",
        "sta_max_paths",
        range=(1, 100000),
        example="1000",
    ),
    ParamSchema(
        param="flow.keep_step_data",
        group="flow",
        name="keep_step_data",
        type="bool",
        default=False,
        applies="all",
        description="Keep intermediate step data after successful publication",
        maps_to="keep_step_data",
        example="true",
    ),
    ParamSchema(
        param="flow.run_analysis",
        group="flow",
        name="run_analysis",
        type="bool",
        default=True,
        applies="all",
        description="Run per-step analysis (metrics, plots, checklist) after each step",
        maps_to="run_analysis",
        example="false",
    ),
    ParamSchema(
        param="flow.skip_display_plots",
        group="flow",
        name="skip_display_plots",
        type="bool",
        default=False,
        applies="all",
        description=(
            "Skip display-only layout thumbnails and plot generation while keeping "
            "QoR metrics and checklists"
        ),
        maps_to="skip_display_plots",
        example="true",
        output_only=True,
    ),
    ParamSchema(
        param=MODE_PARAM,
        group="geometry",
        name="mode",
        type="str",
        default=DEFAULT_MODE,
        choices=GEOMETRY_MODES,
        applies="all",
        description="Save geometry immediately (eager), on demand (lazy), or not at all (off)",
        maps_to={"geometry": "mode"},
        example="lazy",
        output_only=True,
    ),
    ParamSchema(
        param=SNAPSHOT_ALIAS,
        group="geometry",
        name="snapshot",
        type="bool",
        default=True,
        applies="all",
        description="Legacy alias for geometry.mode: true sets eager, false sets off",
        maps_to={"geometry": "snapshot"},
        example="false",
        output_only=True,
    ),
    ParamSchema(
        param="geometry.clock_tree",
        group="geometry",
        name="clock_tree",
        type="bool",
        default=CLOCK_TREE_DEFAULT,
        applies="all",
        description=(
            "Generate clock-tree visualization data for post_floorplan, CTS, and filler "
            "(requires geometry.mode != 'off')"
        ),
        maps_to={"geometry": "clock_tree"},
        example="false",
        output_only=True,
    ),
    ParamSchema(
        param="synthesis.slang_args",
        group="synthesis",
        name="slang_args",
        type="list[str]",
        default=[],
        applies="synthesis",
        description="Extra command-line flags appended to yosys read_slang",
        maps_to={"synthesis": "slang_args"},
        example='["--allow-hierarchical-const"]',
    ),
    ParamSchema(
        param="synthesis.strategy",
        group="synthesis",
        name="strategy",
        type="str",
        default=DEFAULT_SYNTHESIS_STRATEGY,
        applies="synthesis",
        description="Yosys/ABC optimization strategy (DELAY 0-11, AREA 0-8, BALANCE 0-7)",
        maps_to={"synthesis": "strategy"},
        choices=SYNTHESIS_STRATEGY_CHOICES,
        example="AREA 0",
    ),
)

_REPLAY_SCHEMA = ParamSchema(
    param="replay.enabled",
    group="replay",
    name="enabled",
    type="bool",
    default=True,
    applies="all",
    description=(
        "Capture layout Replay for supported steps (requires geometry.mode != 'off'; "
        "lazy mode writes eager snapshots for Replay-captured steps)"
    ),
    maps_to={"replay": "enabled"},
    example="false",
    output_only=True,
)

_QOR_SCHEMAS: tuple[ParamSchema, ...] = (
    ParamSchema(
        "qor.profile",
        "qor",
        "profile",
        "str",
        "balanced",
        "all",
        "QoR scoring profile weighting the timing, power and area dimensions",
        "qor_profile",
        choices=("balanced", "timing_critical", "low_power", "area_optimized"),
        example="timing_critical",
        output_only=True,
    ),
    ParamSchema(
        "qor.power_budget_w",
        "qor",
        "power_budget_w",
        "float",
        0.0,
        "all",
        "Power budget in watts for the QoR power dimension; 0 or unset leaves "
        "the dimension unscored",
        "qor_power_budget_w",
        range=(0.0, None),
        unit="W",
        example="0.5",
        output_only=True,
    ),
)

PARAM_REGISTRY = (
    _SEMANTIC_PARAM_REGISTRY
    + CONFIG_PARAM_SCHEMAS
    + MACRO_SCHEMAS
    + KLAYOUT_SCHEMAS
    + (_REPLAY_SCHEMA, *_QOR_SCHEMAS)
)
_REGISTRY_INDEX = {schema.param: schema for schema in PARAM_REGISTRY}
_REQUIRED_FIELDS = ("param", "group", "name", "type", "default", "applies", "description")


def lookup_schema(key: str) -> ParamSchema | None:
    return _REGISTRY_INDEX.get(key)


def list_schemas() -> tuple[ParamSchema, ...]:
    return PARAM_REGISTRY


def list_groups() -> list[str]:
    return list(dict.fromkeys(schema.group for schema in PARAM_REGISTRY))


def is_known_key(key: str) -> bool:
    return key in _REGISTRY_INDEX


def validate_schema_record(schema: ParamSchema) -> list[str]:
    return [
        f"missing required field: {field}"
        for field in _REQUIRED_FIELDS
        if field != "default" and getattr(schema, field, None) in (None, "")
    ]


@dataclass
class ResolvedParam:
    param: str
    value: object
    default: object
    source: str
    schema: ParamSchema
    #: The step of a step-scoped (PlaceOpt) value; ``None`` for the parameter itself.
    step: str | None = None

    @property
    def is_explicit(self) -> bool:
        return self.source != "default"

    @property
    def key(self) -> str:
        """The override key: ``<step>:<param>`` for a step value, else the parameter."""
        return self.param if self.step is None else step_key(self.step, self.param)


def resolve_parameters(
    toml_overrides=None,
    cli_overrides=None,
    manifest_overrides=None,
    pdk: PDK | str | None = None,
    *,
    workspace_overrides=None,
):
    layers = (
        (normalize_geometry_layer(cli_overrides or {}), "cli"),
        (normalize_geometry_layer(workspace_overrides or {}), "workspace"),
        (normalize_geometry_layer(toml_overrides or {}), "ecc.toml"),
        (normalize_geometry_layer(manifest_overrides or {}), "project.json"),
    )
    pdk_name = pdk.name if isinstance(pdk, PDK) else pdk
    resolved: list[ResolvedParam] = []
    errors: list[str] = []
    for schema in PARAM_REGISTRY:
        default = schema.default_for(pdk_name)
        found = _resolve_key(schema.param, schema, layers, pdk_name, errors)
        value, source = found if found is not None else (default, "default")
        resolved.append(ResolvedParam(schema.param, value, default, source, schema))
        # A step-scoped parameter also resolves each step value a layer sets.
        for step in schema.steps if is_step_scoped(schema) else ():
            found = _resolve_key(step_key(step, schema.param), schema, layers, pdk_name, errors)
            if found is not None:
                value, source = found
                resolved.append(ResolvedParam(schema.param, value, default, source, schema, step))
    by_param = {item.param: item for item in resolved if item.step is None}
    mode = by_param[MODE_PARAM]
    by_param[SNAPSHOT_ALIAS].value = mode.value != "off"
    by_param[SNAPSHOT_ALIAS].source = mode.source
    io_mode = by_param["floorplan.io_placer.mode"].value
    for param_name, default in floorplan_mode_defaults(pdk, io_mode).items():
        item = by_param[param_name]
        item.default = default
        if not item.is_explicit:
            item.value = deepcopy(default)
    if isinstance(pdk, PDK) and pdk.buffers:
        cts_buffers = by_param["cts.buffer_type"]
        cts_buffers.default = list(pdk.buffers)
        if not cts_buffers.value:
            cts_buffers.value = list(pdk.buffers)
    return resolved, errors


def _resolve_key(key, schema, layers, pdk, errors):
    """``(value, source)`` of *key* from the highest layer setting it, or ``None``."""
    for layer, source in layers:
        if key not in layer:
            continue
        value = layer[key]
        if source != "cli":
            value, type_error = validate_schema_type(value, schema)
            if type_error:
                errors.append(type_error)
        # CLI and TOML inputs were validated when parsed. A resolved projection
        # can also carry the catalog's unset placeholder for a direct target.
        errors.extend(validate_value(value, schema, pdk, resolved=True))
        return value, source
    return None


def build_backend_overrides(resolved, *, include_defaults: bool = False):
    overrides = {}
    for item in resolved:
        if item.param == SNAPSHOT_ALIAS:
            continue  # Derived for reads only; never persist a sibling default.
        if not include_defaults and item.source == "default" and item.value == item.default:
            continue
        target, value = item.schema.maps_to, item.value
        if isinstance(target, str):
            overrides[target] = value
        elif isinstance(target, dict):
            for parent, child in target.items():
                overrides.setdefault(parent, {})[child] = value
    return overrides


def build_config_overrides(resolved):
    """The workspace config patch of the explicit *resolved* values.

    Step-scoped (PlaceOpt) values never patch the workspace baseline: each
    step replays its own values (:func:`config_patch` in ``step_config_patch``).
    """
    return config_patch(item for item in resolved if not is_step_scoped(item.schema))


def config_patch(resolved):
    """``{config_key: {json path...}}`` of the explicit direct-config *resolved* values."""
    overrides = {}
    for item in resolved:
        # Parameters stored in the workspace payload (maps_to) are derived from
        # it at refresh; only direct config parameters carry a replay patch.
        if not item.is_explicit or item.schema.maps_to is not None:
            continue
        for target in item.schema.config_targets:
            current = overrides.setdefault(target.config_key, {})
            for key in target.json_path[:-1]:
                current = current.setdefault(key, {})
            current[target.json_path[-1]] = target.render(item.value)
    return overrides


def build_step_params(resolved) -> dict[str, dict[str, object]]:
    """The ``step_params`` payload (``{step: {param: value}}``) of the resolved step values."""
    values: dict[str, dict[str, object]] = {}
    for item in resolved:
        if item.step is not None:
            values.setdefault(item.step, {})[item.param] = deepcopy(item.value)
    return values


def build_pdk_overrides(resolved):
    return {
        item.schema.pdk_target: item.value
        for item in resolved
        if item.schema.pdk_target and item.is_explicit
    }


def parse_step_key(key: str) -> tuple[str | None, ParamSchema | None, str | None]:
    """``(step, schema, error)`` for a possibly step-qualified parameter *key*."""

    step, param = split_step_key(key)
    schema = lookup_schema(param)
    if schema is None:
        return step, None, f"unknown parameter: '{param}'"
    try:
        check_parameter_step(schema, step)
    except ParameterStepError as exc:
        return step, schema, str(exc)
    if step is not None and not is_step_scoped(schema):
        return step, schema, f"{param} is workspace-wide; drop the '{step}:' step prefix"
    return step, schema, None


def parse_cli_overrides(pairs, pdk: str | None = None):
    result, errors = {}, []
    for pair in pairs:
        if "=" not in pair:
            errors.append(f"malformed override: '{pair}' (expected key=value)")
            continue
        key, raw = (part.strip() for part in pair.split("=", 1))
        step, schema, key_error = parse_step_key(key)
        if key_error is not None:
            errors.append(key_error)
            continue
        assert schema is not None  # an unknown parameter is a key error
        # Store the spelling ``resolve_parameters`` looks up (``placement:place.x``).
        key = schema.param if step is None else step_key(step, schema.param)
        try:
            value = parse_value(raw, schema)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        value_errors = validate_value(value, schema, pdk)
        if value_errors:
            errors.extend(value_errors)
            continue
        result[key] = value
    return _parsed_layer(result, errors)


def _parsed_layer(values, errors):
    try:
        return normalize_geometry_layer(values), errors
    except ValueError as exc:
        return {}, [*errors, str(exc)]


def parse_toml_params(params_table, pdk: str | None = None):
    flat, errors = {}, []

    def visit(path, value, step=None):
        key = ".".join(path)
        schema = lookup_schema(key)
        if schema:
            if step is not None:
                key = step_key(step, key)
            _step, _schema, key_error = parse_step_key(key)
            if key_error is not None:
                errors.append(f"{key_error} (ecc.toml)")
                return
            try:
                parsed = parse_value(value, schema) if isinstance(value, str) else value
                parsed, type_error = validate_schema_type(parsed, schema)
                if type_error:
                    errors.append(type_error)
                    return
            except ValueError as exc:
                errors.append(str(exc))
                return
            value_errors = validate_value(parsed, schema, pdk, check_files=False)
            if value_errors:
                errors.extend(value_errors)
                return
            flat[key] = parsed
            return
        if isinstance(value, dict):
            for child, child_value in value.items():
                visit((*path, child), child_value, step)
        else:
            errors.append(f"unknown parameter in ecc.toml: '{key}'")

    for group, value in params_table.items():
        if group == STEP_TABLE and isinstance(value, dict):
            # [params.step.<step>.<group>] holds step-scoped (PlaceOpt) values.
            for step, table in value.items():
                if not isinstance(table, dict):
                    errors.append(f"[params.step.{step}] must be a table")
                    continue
                for child, child_value in table.items():
                    visit((child,), child_value, step)
        elif isinstance(value, dict):
            visit((group,), value)
        else:
            errors.append(f"[params.{group}] must be a table, got {type(value).__name__}")
    return _parsed_layer(flat, errors)
