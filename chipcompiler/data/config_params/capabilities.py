"""Native option contracts and the eligibility of catalog entries for suggestions.

A source contract describes the native revision pinned by this ECC build.
A parameter journal or generated step config cannot attest what an installed
binary consumed, nor can it attribute a measured improvement to an edit.
"""

from collections.abc import Mapping

from chipcompiler.data.param_keys import AGENT_KNOB_MAP, DISPLAY_KEY_MAP
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.parameter_targets import MISSING
from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY

from . import irt, placeopt_native
from .common import ParamSchema
from .placeopt_options import PLACEOPT_OPTIONS
from .scope import is_step_scoped, split_step_key
from .sizer import is_model_input

DIE_MODE = "floorplan.die_builder.mode"


def budget_parameter(key: str) -> bool:
    """Recognize native concurrency controls in global and step-scoped settings."""
    return key.rsplit(".", 1)[-1].lstrip("-") in {
        "thread_number",
        "thread_num",
        "num_threads",
        "max_parallel_corners",
    }


def is_fixed_outline(
    active: object, *, size: object = (), explicit: object = MISSING
) -> bool | None:
    """Only a verified utilization mode with no specified outline can resize a die."""
    if "die_size" in (active, explicit):
        return True
    if not isinstance(size, (list, tuple)):
        return None
    if len(size) >= 2:
        return True
    if not size and active == "die_util" and explicit in (MISSING, active):
        return False
    return None


def workspace_outline(active: object, parameters: Mapping) -> bool | None:
    """Respect a pending explicit mode or dimensions before config regeneration."""
    die = parameters.get("die", {})
    size = die.get("size", ()) if isinstance(die, Mapping) else None
    mode = lookup_schema(DIE_MODE)
    assert mode and mode.config_target
    target = mode.config_target
    node: object = parameters.get(CONFIG_OVERRIDES_KEY, {})
    for field in (target.config_key, *target.json_path):
        if not isinstance(node, Mapping):
            return None
        if field not in node:
            return is_fixed_outline(active, size=size)
        node = node[field]
    return is_fixed_outline(active, size=size, explicit=node)


_OPTIMIZATION_FLAGS = {
    option.json_path: option.cli_flag
    for option in PLACEOPT_OPTIONS
    if option.config_key == "optimization"
}


def native_source(schema: ParamSchema) -> tuple[str, str | None]:
    """The routing table is exhaustive. Audited PlaceOpt CLI controls are tracked."""
    target = schema.config_target
    if target is None:
        return "unknown", None
    path = target.json_path
    if target.config_key == "optimization" and len(path) == 2:
        if path[0] == "cts_legalization":
            return "unsupported", placeopt_native.SOURCE_VERSION
        flag = _OPTIMIZATION_FLAGS.get(path)
        if flag in placeopt_native.CLI_OPTIONS:
            return "supported", placeopt_native.SOURCE_VERSION
    if target.config_key == "routing" and len(path) == 2 and path[0] == "RT":
        status = "supported" if path[1] in irt.JSON_OPTIONS else "unsupported"
        return status, irt.SOURCE_VERSION
    return "unknown", None


def native_support(schema: ParamSchema) -> str:
    return native_source(schema)[0]


def _eligible(schema: ParamSchema, *, fixed_outline: bool | None) -> bool:
    # Retention, instrumentation and execution limits remain manually editable.
    # None is a physical design change under a fixed experiment budget.
    if schema.group == "flow" or schema.reporting_only or budget_parameter(schema.param):
        return False
    if is_model_input(schema):
        return False
    target = schema.config_target
    if target and target.config_key == "floorplan" and target.json_path[:1] == ("die_builder",):
        # An automatic tuning suggestion must never switch how the outline
        # is selected or change explicit dimensions. Manual edits stay valid.
        if target.json_path[1:2] in (("mode",), ("die_size",)):
            return False
        if target.json_path[1:2] == ("die_util",) and fixed_outline is not False:
            return False
    return (
        schema.pdk_target is None
        and not schema.output_only
        and native_support(schema) != "unsupported"
    )


def recommendation_allowed(key: str, *, fixed_outline: bool | None = False) -> bool:
    """Check static eligibility only. Candidate values still need workspace preflight."""
    step, name = split_step_key(key)
    knob = AGENT_KNOB_MAP.get(name)
    canonical = knob.spec_key if knob else DISPLAY_KEY_MAP.get(name, name)
    schema = lookup_schema(canonical)
    if schema is None or not _eligible(schema, fixed_outline=fixed_outline):
        return False
    return step is None or (is_step_scoped(schema) and schema.applies_to(step))


def parameter_support(
    schema: ParamSchema, *, fixed_outline: bool | None = False, observed: bool = False
) -> dict[str, object]:
    native, revision = native_source(schema)
    return {
        "schemaVersion": 1,
        "catalogued": True,
        "native": native,
        "basis": "source" if revision else "unknown",
        "sourceVersion": revision,
        "consumption": "observed" if observed and native == "supported" else "unknown",
        "improved": None,
        "recommendable": _eligible(schema, fixed_outline=fixed_outline),
    }
