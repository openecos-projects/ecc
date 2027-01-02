"""Presentation of project parameter values, including per-step values.

A step-scoped parameter holds one project value per step,
``[params.step.<step>]`` in ``ecc.toml``, keyed ``<step>:<param>``;
``resolve_parameters`` returns each set step value as its own record.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path

from chipcompiler.cli.core.line_records import json_literal
from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.cli.project.config import ProjectConfig
from chipcompiler.cli.project.flow_selection import project_flow_plan, project_preset_step_names
from chipcompiler.cli.project.params import placement_overrides, project_placement_parameters
from chipcompiler.data.config_params.capabilities import (
    DIE_MODE,
    is_fixed_outline,
    parameter_support,
    workspace_outline,
)
from chipcompiler.data.flow.plan import preset_chain
from chipcompiler.data.parameter_schema import ResolvedParam, lookup_schema
from chipcompiler.data.step_parameters import is_step_scoped, step_key
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.parameters import (
    first_parameter_reader,
    parameter_flow_steps,
    workspace_param_value,
)


def record_at_step(by_key: dict, rp, step: str | None):
    """The resolved record holding *rp*'s project value at *step*.

    *by_key* maps :attr:`ResolvedParam.key` to its record. A step-scoped
    parameter takes its ``<step>:<param>`` record there, else *rp* (its default).
    """
    if step is None or not is_step_scoped(rp.schema):
        return rp
    return by_key.get(step_key(step, rp.param), rp)


def placement_record_resolver(
    config: ProjectConfig | None, overrides: Mapping[str, object]
) -> Callable[[ResolvedParam, str | None], ResolvedParam]:
    """Resolve the displayed placement values once per project query."""

    @cache
    def profiles() -> tuple[dict, dict]:
        assert config is not None
        defaults = project_placement_parameters(config, {})
        effective = (
            project_placement_parameters(config, overrides)
            if placement_overrides(overrides)
            else defaults
        )
        return defaults, effective

    def resolve(rp: ResolvedParam, step: str | None) -> ResolvedParam:
        target = rp.schema.config_target
        if (
            config is None
            or step != StepEnum.PLACEMENT.value
            or target is None
            or target.config_key != "placeopt"
            or len(target.json_path) != 1
        ):
            return rp
        defaults, effective = profiles()
        key = target.json_path[0]
        return replace(
            rp,
            value=target.parse(effective[key]) if key in effective else rp.value,
            default=target.parse(defaults[key]) if key in defaults else rp.default,
        )

    return resolve


@dataclass(frozen=True)
class ParameterContext:
    readers: Sequence[tuple[str, str | None]]
    fixed_outline: bool | None
    observed: Mapping[str, str | float] = field(default_factory=dict)


def _project_readers(config: ProjectConfig | None) -> tuple[tuple[str, str], ...]:
    """Use the selected project chain, or the canonical chain for a standalone catalog."""
    if config is None:
        return preset_chain(StepEnum.RTL2GDS.value)
    try:
        plan = project_flow_plan(config, None)
    except ValueError:
        return ()
    if plan is None:
        return ()
    return tuple((step.name, step.tool) for step in plan.steps if step.enabled)


def project_context(
    config: ProjectConfig | None, overrides: Mapping[str, object]
) -> ParameterContext:
    mode = lookup_schema(DIE_MODE)
    assert mode is not None
    active = overrides.get(DIE_MODE, mode.default)
    return ParameterContext(_project_readers(config), is_fixed_outline(active))


def workspace_context(workspace) -> ParameterContext:
    from chipcompiler.analysis.quality.parameters.consumption import observed_parameters
    from chipcompiler.analysis.quality.reader import Workspace

    mode = lookup_schema(DIE_MODE)
    assert mode is not None
    try:
        active = workspace_param_value(workspace, mode, strict=True)
    except (OSError, ValueError):
        active = None
    path = Path(workspace.directory)
    evidence = Workspace(path, path.name, {}, {}, project_params={})
    observed = observed_parameters(evidence)
    return ParameterContext(
        parameter_flow_steps(workspace),
        workspace_outline(active, workspace.parameters.data),
        observed if observed and evidence.unchanged() else {},
    )


def support_fields(
    schema, context: ParameterContext, step: str | None = None, *, value: object = None
) -> dict[str, object]:
    return {
        "firstAffected": first_parameter_reader(schema, context.readers, step),
        "support": parameter_support(
            schema,
            fixed_outline=context.fixed_outline,
            observed=schema.param in context.observed and context.observed[schema.param] == value,
        ),
    }


def plain_support_fields(
    schema, context: ParameterContext, step: str | None = None, *, value: object = None
) -> dict[str, object]:
    """Append the same evidence as JSON to one legacy plain row."""
    fields = support_fields(schema, context, step, value=value)
    result: dict[str, object] = {"support_literal": json_literal(fields["support"])}
    if fields["firstAffected"]:
        result["first_affected"] = fields["firstAffected"]
    return result


def resolve_floorplan_step_alias(selected_step: str, flow_steps: Collection[str]) -> str:
    """Map the shared floorplan config key to pre_floorplan in split-floorplan flows."""
    if (
        selected_step == StepEnum.FLOORPLAN.value
        and StepEnum.FLOORPLAN.value not in flow_steps
        and StepEnum.PRE_FLOORPLAN.value in flow_steps
    ):
        return StepEnum.PRE_FLOORPLAN.value
    return selected_step


def project_list_records(
    ctx: CommandContext,
    resolved: Sequence[ResolvedParam],
    overrides: Mapping[str, object],
    pdk: str | None,
    selected_step: str,
    *,
    show_all: bool,
) -> list[dict]:
    flow_step_names = project_preset_step_names(ctx.config) or []
    flow_steps = set(flow_step_names)
    selected_step = resolve_floorplan_step_alias(selected_step, flow_steps)
    first_flow_step = flow_step_names[0] if flow_step_names else ""
    if selected_step and selected_step != "pdk" and flow_steps and selected_step not in flow_steps:
        return []
    context = (
        project_context(ctx.config, overrides)
        if ctx.output_mode in (OutputMode.JSON, OutputMode.PLAIN)
        else None
    )
    by_key = {rp.key: rp for rp in resolved}
    resolve = placement_record_resolver(ctx.config, overrides)
    records = []
    for rp in resolved:
        schema = rp.schema
        if not schema.in_flow(flow_steps):
            continue
        if rp.step is not None:
            continue  # Step overrides are listed through their parameter's row(s).
        if selected_step and not schema.listed_at(selected_step, first_flow_step):
            continue
        qualified = not selected_step and is_step_scoped(schema)
        steps = schema.steps if qualified else (selected_step or None,)
        for step in steps:
            if qualified and flow_steps and step not in flow_steps:
                continue
            shown = record_at_step(by_key, rp, step)
            if selected_step or show_all or not schema.has_direct_target or shown.is_explicit:
                records.append(
                    list_record(
                        ctx,
                        resolve(shown, step),
                        pdk,
                        step=step,
                        qualified=qualified,
                        context=context,
                    )
                )
    return records


def list_record(
    ctx: CommandContext,
    rp,
    pdk: str | None,
    *,
    step: str | None = None,
    qualified: bool = False,
    context: ParameterContext | None = None,
) -> dict:
    """One ``param list`` row of *rp*.

    In a *step* view the row keeps the plain parameter name unless *qualified*;
    a step-scoped parameter is always inspected at its step (``placement:place.x``).
    """
    s = rp.schema
    inspect_key = step_key(step, s.param) if step is not None and is_step_scoped(s) else rp.key
    record = {
        "param": inspect_key if qualified else (s.param if step is not None else rp.key),
        "group": s.group,
        "name": s.name,
        "value": rp.value,
        "default": rp.default,
        "source": rp.source,
        "type": s.type,
        "applies": s.applies,
        "maps_to": maps_to_str(s.maps_to),
        "description": s.description,
        "inspect": disclosure_cmd(f"ecc param show {inspect_key}", ctx.project),
    }
    if s.config_target is not None:
        record["config_target"] = config_target_str(s.config_target)
    if s.pdk_target is not None:
        record["pdk_target"] = pdk_target_str(s.pdk_target)
    if s.range is not None:
        record["range"] = f"[{s.range[0]}, {s.range[1]}]"
    choices = s.choices_for(pdk)
    if choices is not None:
        record["choices"] = ", ".join(choices)
    if s.unit is not None:
        record["unit"] = s.unit
    if context is not None:
        if ctx.output_mode == OutputMode.PLAIN:
            record.update(plain_support_fields(s, context, step, value=rp.value))
        else:
            record.update(parameter_metadata(s, rp.value, pdk, context, step))
    return record


def maps_to_str(maps_to):
    if maps_to is None:
        return ""
    if isinstance(maps_to, str):
        return maps_to
    parts = [f"{k}.{v}" for k, v in maps_to.items()]
    return ", ".join(parts)


def config_target_str(target) -> str:
    return f"{target.config_key}:{'.'.join(target.json_path)}"


def pdk_target_str(target: str) -> str:
    return f"pdk.overrides:{target}"


def parameter_metadata(
    schema, value: object, pdk: str | None, context: ParameterContext, step: str | None = None
) -> dict[str, object]:
    """Typed catalog metadata shared by project and workspace JSON rows."""
    return {
        "group": schema.group,
        "type": schema.type,
        "range": schema.range,
        "choices": schema.choices_for(pdk),
        "unit": schema.unit,
        "applies": schema.applies,
        "step_scoped": is_step_scoped(schema),
        "description": schema.description,
        "current_value": value,
        **support_fields(schema, context, step, value=value),
    }
