"""Presentation of project parameter values, including per-step values.

A step-scoped (DreamPlace) parameter holds one project value per step,
``[params.step.<step>]`` in ``ecc.toml``, keyed ``<step>:<param>``;
``resolve_parameters`` returns each set step value as its own record.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import cache

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.types import CommandContext, OutputMode
from chipcompiler.cli.project.config import ProjectConfig
from chipcompiler.cli.project.flow_selection import project_preset_step_names
from chipcompiler.cli.project.params import placement_overrides, project_placement_parameters
from chipcompiler.data.parameter_schema import ResolvedParam
from chipcompiler.data.step_parameters import is_step_scoped, step_key
from chipcompiler.data.types import StepEnum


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
            or target.config_key != "dreamplace"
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
    first_flow_step = flow_step_names[0] if flow_step_names else ""
    if selected_step and selected_step != "pdk" and flow_steps and selected_step not in flow_steps:
        return []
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
                    list_record(ctx, resolve(shown, step), pdk, step=step, qualified=qualified)
                )
    return records


def list_record(
    ctx: CommandContext,
    rp,
    pdk: str | None,
    *,
    step: str | None = None,
    qualified: bool = False,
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
    if ctx.output_mode == OutputMode.JSON:
        record.update(parameter_metadata(s, rp.value, pdk))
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


def parameter_metadata(schema, value: object, pdk: str | None) -> dict[str, object]:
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
    }
