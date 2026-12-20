"""Reconstruct WorkspaceSpec and WorkspaceBindings without reading a snapshot."""

from typing import Any

from chipcompiler.data.config_params.scope import is_step_scoped, step_key
from chipcompiler.data.flow.controls import declared_step_subprocess
from chipcompiler.params import list_schemas, workspace_param_value
from chipcompiler.rtl2gds import get_flow_builders, preset_flow, resolve_klayout_signoff
from chipcompiler.utility import JsonReadError


def build_workspace_configuration_projection(
    workspace: Any, *, strict: bool = False
) -> dict[str, Any]:
    """Build configuration fields without reading Snapshot metadata.

    A step-scoped (DreamPlace) parameter is also projected at each declared
    step in the flow under ``<step>:<param>``, with that step's value.
    """
    steps = workspace.flow.steps()
    flow_names = [str(step.get("name", "")) for step in steps if step.get("name")]
    parameters = {}
    for schema in list_schemas():
        if schema.pdk_target is not None:
            continue
        scopes = [None]
        if is_step_scoped(schema):
            scopes += [step for step in schema.steps if step in flow_names]
        for scope in scopes:
            key = schema.param if scope is None else step_key(scope, schema.param)
            try:
                parameters[key] = workspace_param_value(
                    workspace, schema, step=scope, strict=strict
                )
            except (OSError, ValueError, JsonReadError):
                if strict:
                    raise
    klayout_signoff = resolve_klayout_signoff(workspace.parameters.data.get("_flow"))
    flow: dict[str, Any] = {"flowId": _flow_id(flow_names, klayout_signoff=klayout_signoff)}
    if klayout_signoff:
        flow["klayoutSignoff"] = True

    step_subprocess = declared_step_subprocess(workspace.flow.data)
    if step_subprocess is not None:
        flow["stepSubprocess"] = step_subprocess
    if flow_names:
        flow.update({"fromStepId": flow_names[0], "throughStepId": flow_names[-1]})
    inputs, input_bindings = _workspace_inputs(workspace)
    pdk_mode = "manual" if workspace.parameters.data.get("pdk_config") else "default"
    pdk_files, pdk_file_bindings = (
        _workspace_pdk_files(workspace) if pdk_mode == "manual" else ([], {})
    )
    return {
        "workspaceSpec": {
            "schemaVersion": 1,
            "design": {
                "name": workspace.design.name,
                "topModule": workspace.design.top_module,
                "clockPort": str(workspace.parameters.data.get("clock", "")),
            },
            "inputMode": workspace.parameters.data.get("_input_mode")
            if workspace.parameters.data.get("_input_mode") in {"rtl", "postSynthesis", "def"}
            else ("postSynthesis" if workspace.design.origin_def is not None else "rtl"),
            "inputs": inputs,
            "pdk": {
                "familyId": workspace.pdk.name,
                "version": workspace.pdk.version,
                "mode": pdk_mode,
                **({"files": pdk_files} if pdk_files else {}),
            },
            "flow": flow,
            "parameters": parameters,
        },
        "workspaceBindings": {
            "inputs": input_bindings,
            "pdk": {
                "root": str(workspace.pdk.root or ""),
                "version": workspace.pdk.version,
                **({"files": pdk_file_bindings} if pdk_file_bindings else {}),
            },
        },
    }


def _workspace_inputs(workspace: Any) -> tuple[list[dict[str, str]], dict[str, str]]:
    values = []
    input_mode = workspace.parameters.data.get("_input_mode")
    if input_mode == "def":
        pass
    elif input_mode == "postSynthesis" and workspace.design.origin_verilog is not None:
        values.append(("netlist", workspace.design.origin_verilog))
    elif workspace.design.input_filelist is not None:
        values.append(("filelist", workspace.design.input_filelist))
    elif workspace.design.origin_verilog is not None:
        role = "netlist" if workspace.design.origin_def is not None else "rtl"
        values.append((role, workspace.design.origin_verilog))
    for role, path in (
        ("def", workspace.design.origin_def),
        ("goldenNetlist", workspace.design.golden_verilog),
        ("sdc", workspace.pdk.sdc),
        ("spef", workspace.pdk.spef),
    ):
        if path is not None:
            values.append((role, path))
    return (
        [{"inputId": role, "role": role} for role, _path in values],
        {role: str(path) for role, path in values},
    )


def _workspace_pdk_files(workspace: Any) -> tuple[list[dict[str, str]], dict[str, str]]:
    grouped = {
        "tech": [workspace.pdk.tech] if workspace.pdk.tech else [],
        "lef": list(workspace.pdk.lefs),
        "liberty": list(workspace.pdk.libs),
        "mapping": [workspace.pdk.mapping_file] if workspace.pdk.mapping_file else [],
    }
    refs = []
    bindings = {}
    for role, paths in grouped.items():
        for index, path in enumerate(paths):
            file_id = role if len(paths) == 1 else f"{role}-{index}"
            refs.append({"fileId": file_id, "role": role})
            bindings[file_id] = str(path)
    return refs, bindings


def _flow_id(names: list[str], *, klayout_signoff: bool) -> str:
    for flow_id in get_flow_builders():
        built = preset_flow(flow_id, klayout_signoff=klayout_signoff)
        if built is None:
            continue
        candidate = [str(getattr(step, "value", step)) for step, _tool, _state in built]
        if candidate == names:
            return flow_id
        if flow_id == "rtl2gds" and names:
            start = next(
                (index for index, value in enumerate(candidate) if value == names[0]), None
            )
            if start is not None and candidate[start : start + len(names)] == names:
                return flow_id
    return "custom"
