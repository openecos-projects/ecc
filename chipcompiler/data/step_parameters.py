"""Per-step values of step-scoped parameters (the DreamPlace config).

Each DreamPlace step resolves its own config into its step directory, so a
DreamPlace parameter holds one value per flow step instead of one workspace
value. Step values live in the parameter payload under ``step_params``
(``[params.step_params.<step>]`` in ``params.toml``)::

    step_params = {"placement": {"place.target_density": 0.7}, "diff_opt": {...}}

The workspace ``config/dreamplace_ecc.json`` stays the baseline every step
starts from; a step's values are replayed onto it as that step's direct
config patch when the step builds its config.

Project inputs name the step in the key, ``<step>:<param>``: ``[params.step.
<step>]`` tables in ``ecc.toml`` and ``--set <step>:<param>=<value>``.
"""

from collections.abc import Mapping
from copy import deepcopy

from chipcompiler.data.config_params.scope import (
    STEP_KEY_SEPARATOR,
    STEP_PARAMS_KEY,
    STEP_SCOPED_CONFIG,
    STEP_TABLE,
    ParameterStepError,
    check_parameter_step,
    is_step_scoped,
    split_step_key,
    step_key,
)
from chipcompiler.data.parameter_schema import (
    ResolvedParam,
    config_patch,
    lookup_schema,
    parse_step_key,
)

__all__ = [
    "ParameterStepError",
    "STEP_KEY_SEPARATOR",
    "STEP_PARAMS_KEY",
    "STEP_SCOPED_CONFIG",
    "STEP_TABLE",
    "check_parameter_step",
    "is_step_scoped",
    "parse_step_key",
    "set_step_value",
    "split_step_key",
    "step_config_patch",
    "step_key",
    "step_parameter_view",
    "step_value",
    "step_values",
    "unset_step_value",
]


def step_values(parameters: Mapping[str, object]) -> dict[str, dict[str, object]]:
    raw = parameters.get(STEP_PARAMS_KEY)
    if not isinstance(raw, Mapping):
        return {}
    return {str(step): dict(values) for step, values in raw.items() if isinstance(values, Mapping)}


def step_value(parameters: Mapping[str, object], step: str, param: str, missing: object) -> object:
    values = step_values(parameters).get(step, {})
    return deepcopy(values[param]) if param in values else missing


def set_step_value(parameters: dict, step: str, param: str, value: object) -> None:
    values = step_values(parameters)
    values.setdefault(step, {})[param] = deepcopy(value)
    parameters[STEP_PARAMS_KEY] = values


def unset_step_value(parameters: dict, step: str, param: str) -> None:
    values = step_values(parameters)
    values.get(step, {}).pop(param, None)
    values = {name: entries for name, entries in values.items() if entries}
    if values:
        parameters[STEP_PARAMS_KEY] = values
    else:
        parameters.pop(STEP_PARAMS_KEY, None)


def step_config_patch(parameters: Mapping[str, object], step: str) -> dict:
    """*step*'s values as a direct config patch (``{config_key: {json path...}}``)."""

    resolved = []
    for param, value in step_values(parameters).get(step, {}).items():
        schema = lookup_schema(param)
        if schema is not None:
            resolved.append(ResolvedParam(param, value, schema.default, "workspace", schema))
    return config_patch(resolved)


def step_parameter_view(parameters: Mapping[str, object], step: str) -> dict:
    """The parameter payload as *step* sees it: its values merged into the config patch.

    The step's patch is merged over the workspace patch, so builders that
    replay ``config_overrides`` (and treat its keys as explicit) apply the
    step's own values without knowing about steps.
    """
    from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY

    view = deepcopy(dict(parameters))
    patch = step_config_patch(parameters, step)
    if not patch:
        return view
    merged = view.get(CONFIG_OVERRIDES_KEY)
    merged = deepcopy(merged) if isinstance(merged, dict) else {}
    for config_key, values in patch.items():
        # Config keys match case-insensitively (``config_path_for_key``); merge
        # into the workspace spelling so the step value is not a losing sibling.
        existing = next((key for key in merged if key.casefold() == config_key.casefold()), None)
        _merge(merged, {existing or config_key: values})
    view[CONFIG_OVERRIDES_KEY] = merged
    return view


def _merge(target: dict, patch: Mapping) -> None:
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = deepcopy(value)
