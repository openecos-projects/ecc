#!/usr/bin/env python
"""Read-only preflight facts for workspace step execution."""

from dataclasses import asdict, fields
from pathlib import Path
from types import SimpleNamespace

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record, warning_record
from chipcompiler.cli.core.types import CommandResult

_PDK_GDS_STEPS = frozenset({"harden", "gds", "drc", "lvs", "antenna_check"})
_PDK_MAPPING_STEPS = frozenset({"filler", "harden"})
_PDK_RCX_STEPS = frozenset({"rcx"})
_PDK_SDC_STEPS = frozenset({"sta", "power_analysis", "harden"})


def _issue(component: str, detail: str, remediation: str, *, required: bool = True) -> dict:
    return {
        "component": component,
        "status": "fail",
        "required": required,
        "detail": detail,
        "remediation": remediation,
    }


def macro_gds_warnings(lefs, gds) -> list[dict]:
    """Advisory only: LEFs may declare more blocks than the design instantiates."""
    from chipcompiler.tools.ecc.gds_merge import derive_gds_from_lefs, missing_macro_layouts

    paths = list(map(Path, lefs))
    libraries = list(map(Path, gds)) or derive_gds_from_lefs(paths)
    try:
        missing = missing_macro_layouts(paths, libraries)
    except (ImportError, OSError, RuntimeError) as exc:
        return [warning_record("macro_gds_unverified", reason=f"Cannot check macro GDS: {exc}")]
    if not missing:
        return []
    return [
        warning_record(
            "missing_macro_gds",
            masters=missing,
            reason=(
                f"No matching GDS layout for LEF BLOCK master(s): {', '.join(missing)}. "
                "If used, these macros will remain abstract. Include their libraries in "
                "pdk.gds alongside the existing standard-cell and IO libraries."
            ),
        )
    ]


def streamout_warnings(pdk, selected) -> list[dict]:
    from chipcompiler.data.pdk import PDK

    if not isinstance(pdk, PDK) or not _PDK_MAPPING_STEPS.intersection(selected):
        return []
    return macro_gds_warnings(pdk.lefs, pdk.gds)


def pdk_issues_for_config(cfg, step_names, *, warnings=None) -> list[dict]:
    """Validate the project-selected PDK before a fresh workspace is created."""
    if cfg is None:
        return []

    from chipcompiler.cli.project.config import resolve_pdk_overrides, resolve_pdk_root
    from chipcompiler.data.pdk import get_pdk

    root = resolve_pdk_root(cfg)
    if not root:
        return [
            _issue(
                "pdk",
                f"pdk.name={cfg.pdk_name}",
                "Set pdk.root in ecc.toml, or export ECC_PDK_ROOT pointing at the "
                "icsprout55-pdk checkout.",
            )
        ]
    try:
        pdk = get_pdk(cfg.pdk_name, root, overrides=resolve_pdk_overrides(cfg), validate=False)
    except (OSError, ValueError) as exc:
        return [_issue("pdk", root, str(exc))]
    # SDC is generated during workspace creation, so only the PDK contents
    # and target-specific mapping requirement can be checked here.
    issues = pdk_issues(pdk, step_names, check_sdc=False)
    if not issues and warnings is not None:
        warnings.extend(streamout_warnings(pdk, step_names))
    return issues


def pdk_problem_for_project(
    cfg, flow_config=None, *, warnings=None, missing_files: list[Path] | None = None
) -> str | None:
    """Name what the PDK lacks for a fresh run of the project's flow; None when ready.

    Commands that judge a PDK without running it answer with the checks
    `ecc run` applies before it creates a workspace.
    """
    from chipcompiler.cli.project.flow_selection import project_flow_plan

    try:
        plan = project_flow_plan(cfg, flow_config)
    except ValueError:
        # Config validation reports an invalid step policy.
        plan = None
    issues = pdk_issues_for_config(cfg, plan.enabled_steps if plan else (), warnings=warnings)
    if missing_files is not None:
        # Reuse the selected flow's file checks rather than scanning the PDK again.
        missing_files.extend(
            Path(issue["path"])
            for issue in issues
            if issue.get("kind") in {"missing", "wrong_path"}
        )
    failure = preflight_failure({"issues": issues})
    return failure["reason"] if failure else None


def whitespace_path_problem(cfg, flow_config, path: str, *, selected_steps=None) -> str | None:
    """Say why a workspace at *path* cannot run the project's flow; None when it can.

    Sizer reads its inputs from a command file whose values cannot hold
    whitespace, so a flow with a Sizer step needs a workspace path without any.
    A flow without such a step (``syn_sta``) runs in any directory.
    """
    if not any(char.isspace() for char in path):
        return None
    from chipcompiler.cli.project.flow_selection import project_flow_plan
    from chipcompiler.data.types import ToolName

    if selected_steps is None:
        try:
            plan = project_flow_plan(cfg, flow_config)
        except ValueError:
            return None
        if plan is None:
            return None
        selected_steps = [step for step in plan.steps if step.enabled]
    steps = [step.name for step in selected_steps if step.tool == ToolName.SIZER.value]
    if not steps:
        return None
    return (
        f"the path contains whitespace, which Sizer ({', '.join(steps)}) cannot read: {path}; "
        "use a project directory and a workspace name without spaces"
    )


def missing_rcx_pdk_files(pdk, *, config_path: Path | None = None) -> tuple[list[dict], list[str]]:
    """Report missing inputs; a basename match elsewhere is a hint, never a substitute."""
    from chipcompiler.data.workspace.rcx_config import rcx_required_files

    required, errors = rcx_required_files(pdk, config_path=config_path)
    missing = [(role, path) for role, path in required if not path.is_file()]
    matches: dict[str, list[str]] = {path.name: [] for _, path in missing}
    if matches and pdk.root is not None:
        for candidate in pdk.root.rglob("*"):
            if candidate.name in matches and candidate.is_file():
                matches[candidate.name].append(str(candidate.relative_to(pdk.root)))
    return [
        {
            "role": role,
            "path": str(path),
            "kind": "wrong_path" if matches[path.name] else "missing",
            "found_at": sorted(matches[path.name]),
        }
        for role, path in missing
    ], errors


def _rcx_issues(pdk, config_path: Path | None) -> list[dict]:
    from chipcompiler.utility import JsonReadError

    if config_path is not None and not config_path.is_file():
        return []  # config_issues reports missing or corrupt workspace JSON.
    try:
        missing, errors = missing_rcx_pdk_files(pdk, config_path=config_path)
    except JsonReadError:
        return []
    except (OSError, ValueError) as exc:
        return [_issue("pdk-rcx", "rcx_ecc.json", str(exc))]

    issues = [_issue("pdk-rcx", "rcx_ecc.json", error) for error in errors]
    for item in missing:
        role, path = item["role"], item["path"]
        if item["kind"] == "wrong_path":
            found = ", ".join(item["found_at"])
            reason = f"RCX {role} wrong_path: expected {path}, found {found} under the PDK root."
        else:
            reason = f"Restore missing RCX {role}: {path}."
        issues.append(_issue("pdk-rcx", path, reason) | item)
    return issues


def pdk_issues(
    pdk, step_names, *, check_sdc: bool = True, rcx_config_path: Path | None = None
) -> list[dict]:
    """Validate PDK files and step-specific PDK resources without mutating state."""
    if pdk is None:
        return [_issue("pdk", "", "The workspace has no loaded PDK.")]

    issues: list[dict] = []
    root = str(getattr(pdk, "root", "") or "")
    from chipcompiler.data.pdk import PDK

    try:
        if isinstance(pdk, PDK):
            pdk.validate(check_gds=False)
        else:
            pdk.validate()
    except (OSError, ValueError) as exc:
        issues.append(_issue("pdk", root, str(exc)))

    selected = set(step_names)
    if selected & _PDK_GDS_STEPS:
        from chipcompiler.tools.ecc.gds_merge import derive_gds_from_lefs

        gds = pdk.gds or derive_gds_from_lefs(pdk.lefs)
        if not gds or not all(Path(p).is_file() for p in gds):
            issues.append(
                _issue("pdk-gds", root, "Configure pdk.overrides.gds with the cell GDS files.")
            )
    mapping_steps = sorted(selected & _PDK_MAPPING_STEPS)
    if mapping_steps:
        mapping_file = getattr(pdk, "mapping_file", None)
        if not mapping_file:
            issues.append(
                _issue(
                    "pdk-layermap",
                    f"selected steps: {', '.join(mapping_steps)}",
                    "Set pdk.overrides.mapping_file to the PDK GDS layer map "
                    "(for example techfile/icsprout55.layermap).",
                )
            )
        elif not Path(mapping_file).is_file():
            issues.append(
                _issue(
                    "pdk-layermap",
                    str(mapping_file),
                    "Restore pdk.mapping_file or reinstall the PDK with its layer map.",
                )
            )

    if selected & _PDK_RCX_STEPS:
        issues.extend(_rcx_issues(pdk, rcx_config_path))

    sdc_steps = sorted(selected & _PDK_SDC_STEPS) if check_sdc else []
    if sdc_steps:
        sdc_path = getattr(pdk, "sdc", None)
        if not sdc_path:
            issues.append(
                _issue(
                    "pdk-sdc",
                    f"selected steps: {', '.join(sdc_steps)}",
                    "Provide design.sdc or regenerate the workspace constraints before running.",
                )
            )
        elif not Path(sdc_path).is_file():
            issues.append(
                _issue(
                    "pdk-sdc",
                    str(sdc_path),
                    "Restore the workspace SDC file before running timing or signoff steps.",
                )
            )
    return issues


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


def emir_technology_remediation(emir) -> str | None:
    """Check the effective configuration before a fresh run or a rerun."""
    from chipcompiler.data.config_params.emir import technology_file_problem

    value = emir.get("technology_file_path") if isinstance(emir, dict) else None
    if problem := technology_file_problem(value):
        return (
            f"{problem} Run `ecc param set emir.technology_file_path /path/to/process.tech`"
            " and add `--workspace NAME` for an existing workspace."
        )
    return None


def config_issues(workspace, selected_steps) -> list[dict]:
    """Validate workspace config files and external paths they reference."""
    from chipcompiler.data.workspace import step_config_paths
    from chipcompiler.utility import json_read
    from chipcompiler.utility.json import JsonReadError, json_read_strict

    workspace_dir = getattr(workspace, "directory", None)
    config = getattr(workspace, "config", None)
    if workspace_dir is None or not isinstance(config, dict):
        return []

    issues: list[dict] = []
    for step in selected_steps:
        for path in step_config_paths(workspace_dir, step.name, step.tool):
            # macro_location.tcl is a handoff written by macro placement and
            # refreshed for post_floorplan; it is checked only when that step
            # actually consumes it.
            if path.name == "macro_location.tcl" and step.name != "post_floorplan":
                continue
            if not path.is_file():
                issues.append(
                    _issue(
                        "config",
                        str(path),
                        "Restore the workspace configuration file or recreate the workspace.",
                    )
                )

            elif path.suffix == ".json":
                try:
                    if not isinstance(json_read_strict(path), dict):
                        raise JsonReadError(f"Expected a JSON object in {path}.")
                except (JsonReadError, OSError) as exc:
                    issues.append(_issue("config", str(path), str(exc)))

    selected_names = {step.name for step in selected_steps}
    if "emir" in selected_names:
        emir_path = config.get("emir")
        emir = json_read(emir_path) if emir_path else {}
        if remediation := emir_technology_remediation(emir):
            issues.append(_issue("config-emir", str(emir_path or "emir_ecc.json"), remediation))
        if (
            "post_floorplan" in selected_names
            and isinstance(emir, dict)
            and not emir.get("ploc_file_path")
        ):
            floorplan_path = config.get("floorplan")
            floorplan = json_read(floorplan_path) if floorplan_path else {}
            pdn = floorplan.get("pdn_generator", {}) if isinstance(floorplan, dict) else {}
            if isinstance(pdn, dict) and pdn.get("source_mode") == "external":
                issues.append(
                    _issue(
                        "config-emir",
                        str(emir_path or "emir_ecc.json"),
                        "floorplan.pdn_generator.source_mode is 'external' so post_floorplan "
                        "skips power.ploc generation; set emir.ploc_file_path or choose "
                        "another source_mode.",
                    )
                )
    return issues


def preflight_failure(preflight: dict) -> dict | None:
    """Return the blocking failure for a preflight result, if any."""
    missing = preflight.get("missing_inputs", [])
    if missing:
        return {
            "error": "step_input_missing",
            "reason": str(missing),
            "missing_inputs": missing,
        }
    issues = preflight.get("issues", [])
    if not issues:
        return None
    reason = "; ".join(
        f"{issue['component']}: {issue.get('remediation') or issue.get('detail')}"
        for issue in issues
    )
    return {"error": "env_not_ready", "reason": reason}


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


def planned_input_facts(
    steps_by_name, selected: list[str], states: dict
) -> tuple[list[dict], list[dict]]:
    """Classify resolved inputs against earlier outputs of the selected execution plan."""
    step_facts = []
    missing = []
    producers = {}
    for name in selected:
        step = steps_by_name.get(name)
        inputs = {}
        if step is not None:
            for field in fields(step.input):
                if field.name == "db":
                    # The backend falls back to DEF/Verilog when its database is absent.
                    # LEC exposes its required golden input separately.
                    continue
                if field.name == "def_" and name == "pre_floorplan":
                    continue
                value = getattr(step.input, field.name)
                if value is None:
                    continue
                path = Path(value)
                input_name = "def" if field.name == "def_" else field.name
                exists = path.is_file()
                fact = {"path": str(path), "exists": exists}
                inputs[input_name] = fact
                if not exists:
                    producer = producers.get(str(path))
                    if producer:
                        fact["producer"] = producer
                        fact["producer_state"] = str(states.get(producer, "")).lower()
                    if not producer or fact["producer_state"] in {"success", "invalid"}:
                        missing.append({"step": name, "input": input_name, "path": str(path)})
            for path in _step_outputs(step):
                producers[path] = name
        step_facts.append(
            {
                "step": name,
                "tool": getattr(step, "tool", None),
                "inputs": inputs,
            }
        )

    return step_facts, missing


def output_paths(flow, executed: list[str]) -> dict[str, list[str]]:
    """Return existing and declared output paths for executed steps."""
    steps_by_name = {step.name: step for step in getattr(flow, "workspace_steps", ())}
    return {name: _step_outputs(steps_by_name.get(name)) for name in executed}


def _step_outputs(step) -> list[str]:
    paths = []
    if output := getattr(step, "output", None):
        for field in fields(output):
            value = getattr(output, field.name)
            values = value if isinstance(value, list) else [value]
            paths.extend(str(path) for path in values if path)
    return paths


def pdk_consumers(component: str) -> frozenset[str]:
    return {
        "pdk-gds": _PDK_GDS_STEPS,
        "pdk-sdc": _PDK_SDC_STEPS,
        "pdk-layermap": _PDK_MAPPING_STEPS,
        "pdk-rcx": _PDK_RCX_STEPS,
    }.get(component, frozenset())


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
