#!/usr/bin/env python
"""Read-only preflight facts for workspace step execution."""

from dataclasses import asdict

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandResult
from chipcompiler.cli.project import readiness
from chipcompiler.cli.project.readiness import (
    _PDK_GDS_STEPS,
    _PDK_MAPPING_STEPS,
    _PDK_SDC_STEPS,
    _issue,
    config_issues,
    macro_gds_warnings,
    pdk_consumers,
    pdk_issues,
    pdk_issues_for_config,
    preflight_failure,
    streamout_warnings,
    whitespace_path_problem,
)
from chipcompiler.project.inputs.plan import _step_outputs, output_paths, planned_input_facts

__all__ = [
    "pdk_problem_for_project",
    "tool_issues",
    "build_run_preflight",
    "_PDK_GDS_STEPS",
    "_PDK_MAPPING_STEPS",
    "_PDK_SDC_STEPS",
    "_issue",
    "_step_outputs",
    "config_issues",
    "macro_gds_warnings",
    "output_paths",
    "pdk_consumers",
    "pdk_issues",
    "pdk_issues_for_config",
    "planned_input_facts",
    "preflight_failure",
    "streamout_warnings",
    "whitespace_path_problem",
]


def pdk_problem_for_project(cfg, flow_config=None, *, warnings=None) -> str | None:
    return readiness.pdk_problem_for_project(
        cfg, flow_config, warnings=warnings, check=pdk_issues_for_config
    )


def tool_issues(selected_steps, *, static: bool = False) -> list[dict]:
    """Probe only the host tools required by the selected workspace steps."""
    probes = [(step.name, step.tool, "Unstart") for step in selected_steps if step.tool]
    if not probes:
        return []

    from chipcompiler.cli.inspection import env_probe

    components = env_probe.probe_components_for_steps(probes)
    if static:
        results = [env_probe.static_probe(component) for component in components]
    else:
        results = env_probe.probe_environment(components)
    return [
        asdict(result) for result in results if result.status == env_probe.FAIL and result.required
    ]


def build_run_preflight(
    flow, selected: list[str], *, only: str | None, force: bool, warnings=None
) -> dict:
    """Describe the selected steps without changing workspace state."""
    workspace = getattr(flow, "workspace", None)
    ledger = getattr(workspace, "flow", None)
    records = getattr(ledger, "data", {}).get("steps", [])
    states = {s["name"]: s.get("state") for s in records}
    steps_by_name = {step.name: step for step in getattr(flow, "workspace_steps", ())}
    selected_steps = [steps_by_name[name] for name in selected if name in steps_by_name]
    step_facts, missing = planned_input_facts(steps_by_name, selected, states)
    tool_problems = tool_issues(selected_steps)
    pdk_problems = (
        pdk_issues(
            getattr(workspace, "pdk", None),
            selected,
            rcx_config_path=getattr(workspace, "config", {}).get("rcx"),
        )
        if workspace is not None
        else []
    )
    # Existing runs preflight before EngineFlow builds the workspace steps.
    tools = {s["name"]: s.get("tool") for s in records}
    config_steps = [
        steps_by_name[name]
        if name in steps_by_name
        else SimpleNamespace(name=name, tool=tools.get(name))
        for name in selected
    ]
    config_problems = config_issues(workspace, config_steps) if workspace is not None else []
    issues = [*tool_problems, *pdk_problems, *config_problems]
    if not issues and warnings is not None:
        warnings.extend(streamout_warnings(getattr(workspace, "pdk", None), selected))
    return {
        "selector": {"only": only, "force": force},
        "selected_steps": step_facts,
        "missing_inputs": missing,
        "tool_issues": tool_problems,
        "pdk_issues": pdk_problems,
        "config_issues": config_problems,
        "issues": issues,
        "ready": not missing and not issues,
    }


def _preflight_environment(
    preset: str | None,
    project: str | None,
    flow_config: dict | None = None,
    cfg=None,
) -> CommandResult | None:
    """Fail fast when the tools a fresh flow target needs are missing.

    The probe set comes from the preset's builder output filtered by the
    effective skip policy, so a skipped step's tool is never probed.

    None means ready.
    """
    from chipcompiler.cli.inspection import env_probe
    from chipcompiler.rtl2gds import (
        resolve_insert_steps,
        resolve_klayout_signoff,
        resolve_lec_engine,
        resolve_skip_steps,
    )

    if preset is None:
        return None
    from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver

    skip = resolve_skip_steps(
        flow_config,
        materials=ProjectNoClockDecisionResolver(cfg).materials(),
    )
    lec_engine = resolve_lec_engine(flow_config)
    insert = resolve_insert_steps(flow_config)
    klayout_signoff = resolve_klayout_signoff(flow_config)
    probes = env_probe.probe_environment(
        env_probe.probe_components_for_preset(
            preset,
            skip=skip,
            lec_engine=lec_engine,
            insert=insert,
            klayout_signoff=klayout_signoff,
        )
    )
    from chipcompiler import rtl2gds as rtl2gds_api

    steps = rtl2gds_api.preset_flow(preset, klayout_signoff=klayout_signoff) or []
    steps = rtl2gds_api.insert_flow_steps(
        rtl2gds_api.filter_flow_steps(rtl2gds_api.substitute_lec_engine(steps, lec_engine), skip),
        insert,
        lec_engine,
    )
    step_names = [getattr(step, "value", str(step)) for step, _tool, _state in steps]
    resource_issues = pdk_issues_for_config(cfg, step_names)
    return _preflight_failures(probes, project, preset, resource_issues)


def _preflight_flow_range(flow_config: dict, project: str | None, cfg=None) -> CommandResult | None:
    """Fail fast when the tools a fresh flow range needs are missing.

    The selected range already names its tools, so a missing tool is a
    preflight failure before any manifest registration or workspace
    creation — not a discovery made mid-creation. The range is sliced
    from the policy-filtered chain, matching ledger creation.
    """
    from chipcompiler.cli.inspection import env_probe
    from chipcompiler.cli.project.config import ProjectNoClockDecisionResolver
    from chipcompiler.rtl2gds import (
        build_flow_range,
        resolve_insert_steps,
        resolve_klayout_signoff,
        resolve_lec_engine,
        resolve_skip_steps,
    )

    try:
        steps = build_flow_range(
            flow_config["start_step"],
            flow_config["end_step"],
            skip=resolve_skip_steps(
                flow_config,
                materials=ProjectNoClockDecisionResolver(cfg).materials(),
            ),
            lec_engine=resolve_lec_engine(flow_config),
            insert=resolve_insert_steps(flow_config),
            klayout_signoff=resolve_klayout_signoff(flow_config),
        )
    except ValueError:
        # Range spellings are validated where they are declared (CLI ranges
        # during argument handling, manifest ranges at load time); an
        # unresolvable range here degrades to no preflight, never a new
        # failure mode in front of the run.
        return None
    probes = env_probe.probe_environment(env_probe.probe_components_for_steps(steps))
    step_names = [getattr(step, "value", str(step)) for step, _tool, _state in steps]
    resource_issues = pdk_issues_for_config(cfg, step_names)
    return _preflight_failures(probes, project, None, resource_issues)


def _preflight_failures(
    probes, project: str | None, preset: str | None, extra_issues=()
) -> CommandResult | None:
    """Map failed probes to env_not_ready; None means ready."""
    from chipcompiler.cli.inspection import env_probe

    failures = [p for p in probes if p.status == env_probe.FAIL]
    failures.extend(extra_issues)
    if not failures:
        return None

    def field(item, name, default: object = ""):
        return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)

    records = [
        error_record(
            "env_not_ready",
            reason="; ".join(
                f"{field(item, 'component')}: {field(item, 'remediation') or field(item, 'detail')}"
                for item in failures
            ),
            preset=preset,
            doctor=disclosure_cmd("ecc doctor", project),
        )
    ]
    records.extend(
        {
            "component": field(item, "component"),
            "status": field(item, "status", "fail"),
            "required": field(item, "required", default=True),
            "detail": field(item, "detail"),
            "remediation": field(item, "remediation"),
        }
        for item in failures
    )
    return CommandResult.err(records)
