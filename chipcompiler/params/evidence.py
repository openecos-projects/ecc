"""Per-step record of the parameters that fed a step, for tracing and review.

``params.json`` sits beside ``req.json``/``rsp.json`` in the step directory. It
is evidence only: no step reads it as input, so the worker's inputs stay
``req.json``-only. The run event log reports its non-default entries
(``chipcompiler.engine.step.outcome``).
"""

import logging
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.flow.controls import MODE_PARAM, SNAPSHOT_ALIAS
from chipcompiler.data.parameter_schema import list_schemas, lookup_schema
from chipcompiler.data.step_parameters import is_step_scoped, step_key
from chipcompiler.data.tool.config_reads import step_config_keys
from chipcompiler.data.workspace.config_overrides import config_path_for_key
from chipcompiler.data.workspace.parameters import (
    PARAM_SOURCES_KEY,
    WORKSPACE_PARAM_OVERRIDES_KEY,
    workspace_param_default,
    workspace_param_value,
)
from chipcompiler.utility import json_read, json_write

logger = logging.getLogger(__name__)

EVIDENCE_FILE = "params.json"


def _source(parameters: Mapping[str, object], schema: ParamSchema, step: str | None) -> str:
    """The layer a value came from: workspace edit, recorded creation layer, or default.

    *step* scopes the lookup for a step-scoped parameter.
    """
    keys = (
        (MODE_PARAM, SNAPSHOT_ALIAS)
        if schema.param in (MODE_PARAM, SNAPSHOT_ALIAS)
        else (schema.param,)
    )
    journal = parameters.get(WORKSPACE_PARAM_OVERRIDES_KEY)
    if isinstance(journal, list) and any(
        isinstance(record, dict) and record.get("key") in keys and record.get("step") == step
        for record in journal
    ):
        return "workspace"
    recorded = parameters.get(PARAM_SOURCES_KEY)
    if isinstance(recorded, Mapping):
        for key in keys:
            source = recorded.get(key if step is None else step_key(step, key))
            if isinstance(source, str):
                return source
    return "default"


def is_untouched_default(workspace: Any, param: str, step: str | None, value: object) -> bool:
    """Whether *value*, which a tool used for *param* at *step*, is the default nobody set.

    Both must hold: no layer set the parameter, and the value is the default.
    False for an unknown parameter or parameters that cannot be read: asking
    never fails a step.
    """
    try:
        schema = lookup_schema(param)
        if schema is None:
            return False
        scope = step if is_step_scoped(schema) else None
        if _source(workspace.parameters.data, schema, scope) != "default":
            return False
        return bool(workspace_param_default(workspace, schema) == value)
    except Exception as exc:
        logger.debug("default of %s not resolved: %s", param, exc)
        return False


def _config_values(
    workspace: Any,
    schemas: list[ParamSchema],
    consumed: Collection[str],
    directory: Path | None,
) -> dict[str, dict[str, object]]:
    """The values those parameters hold in the configs the step consumes.

    Keyed by config key and JSON path; targets in configs this step and tool do
    not read (for example a fanned-out DreamPlace layer at the route step) are
    left out so the record shows what actually reaches the tool. A config the
    step resolved into its own ``config/`` directory (DreamPlace) is read there.
    """
    values: dict[str, dict[str, object]] = {}
    consumed_keys = {key.casefold() for key in consumed}
    for schema in schemas:
        for target in schema.config_targets:
            if target.config_key.casefold() not in consumed_keys:
                continue
            path = config_path_for_key(dict(workspace.config), target.config_key)
            if path is None:
                continue
            step_local = directory / "config" / Path(path).name if directory else None
            if step_local is not None and step_local.is_file():
                path = step_local
            if not Path(path).is_file():
                continue
            node: object = json_read(path)
            for key in target.json_path:
                node = node.get(key) if isinstance(node, dict) else None
            values.setdefault(target.config_key, {})[".".join(target.json_path)] = node
    return values


def build_step_parameter_record(
    workspace: Any, step_name: str, tool: str, directory: Path | None = None
) -> dict[str, Any]:
    """Step-applicable parameters with value, default and source, plus the config they reach."""
    parameters: Mapping[str, object] = workspace.parameters.data
    step = str(step_name)
    schemas = sorted(
        (
            schema
            for schema in list_schemas()
            if schema.pdk_target is None and (schema.workspace_wide or schema.applies_to(step))
        ),
        key=lambda schema: schema.param,
    )
    records = []
    readable: list[ParamSchema] = []
    for schema in schemas:
        scope = step if is_step_scoped(schema) else None
        try:
            value = workspace_param_value(workspace, schema, step=scope)
        except (OSError, ValueError):
            continue
        readable.append(schema)
        records.append(
            {
                "param": schema.param,
                "value": value,
                "default": workspace_param_default(workspace, schema),
                "source": _source(parameters, schema, scope),
            }
        )
    return {
        "step": step_name,
        "tool": tool,
        "parameters": records,
        "config": _config_values(workspace, readable, step_config_keys(step_name, tool), directory),
    }


def write_step_parameter_evidence(workspace: Any, step: Any, directory: Path) -> bool:
    """Write ``params.json`` into *directory*; evidence must never fail the step."""
    try:
        record = build_step_parameter_record(
            workspace, str(step.name), str(step.tool), Path(directory)
        )
        return json_write(Path(directory) / EVIDENCE_FILE, record)
    except Exception as exc:
        logger.warning("step parameter evidence not written for %s: %s", step.name, exc)
        return False


def changed_parameters(step_directory: str | Path) -> list[dict[str, Any]]:
    """The parameters that fed the step from a project, workspace or run setting."""
    payload = json_read(Path(step_directory) / EVIDENCE_FILE)
    parameters = payload.get("parameters")
    return [
        parameter
        for parameter in (parameters if isinstance(parameters, list) else [])
        if isinstance(parameter, dict) and parameter.get("source") != "default"
    ]
