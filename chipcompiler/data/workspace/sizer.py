"""Validate PlaceOpt optimization RC model edits against workspace configuration."""

from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path

from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.parameter_schema import ResolvedParam, build_config_overrides
from chipcompiler.data.tool.sizer_rc import (
    hold_rc_mode,
    placement_wire_rc,
    validate_global_routing_rc,
)
from chipcompiler.utility.json import JsonReadError, json_read_strict

from .config_overrides import merge_config_patch


class SizerEditError(ValueError):
    def __init__(self, key: str, code: str, message: str):
        self.key = key
        self.code = code
        super().__init__(f"{key}: {message}")


def rc_edits(changes: Iterable[tuple[ParamSchema, object]]) -> list[ResolvedParam]:
    """Only RC changes require a model profile. Leave unrelated edits independent."""
    edits = []
    for schema, value in changes:
        target = schema.config_target
        if (
            target
            and target.config_key == "optimization"
            and target.json_path[1:2]
            in (
                ("global_routing_rc",),
                ("placement_wire_rc",),
                ("rc_mode",),
            )
        ):
            edits.append(ResolvedParam(schema.param, value, schema.default, "workspace", schema))
    return edits


def check_workspace_rc(
    path: Path | None, changes: Iterable[tuple[ParamSchema, object]], *, require_active: bool
) -> None:
    """Read a profile only if the patch affects the parasitic model."""
    edits = rc_edits(changes)
    if not edits:
        return
    try:
        config = json_read_strict(path) if path else None
    except (OSError, JsonReadError, RecursionError) as exc:
        raise ValueError("Cannot read the optimization RC configuration") from exc
    validate_rc_edits(config, edits, require_active=require_active)


def validate_rc_edits(
    config: dict | None, edits: list[ResolvedParam], *, require_active: bool
) -> None:
    """Use the same deep merge and mode-specific validators as the step builder.

    Manual configuration may prepare an inactive model for a later switch.
    A tuning preview must only suggest changes that affect the chosen mode.
    """
    if not edits:
        return
    key = edits[0].param
    if not isinstance(config, dict):
        raise SizerEditError(key, "missing_parameters", "Optimization configuration unavailable")
    try:
        result = deepcopy(config)
        patch = build_config_overrides(edits)["optimization"]
        merge_config_patch(result, patch)
        if "setup_stage" in patch:
            raw = result["setup_stage"]["global_routing_rc"]
            if raw != {}:
                validate_global_routing_rc(raw, stage="setup_stage")
        if "hold_stage" not in patch:
            return
        changes = patch["hold_stage"]
        hold = result["hold_stage"]
        mode = hold_rc_mode(hold)
        active = "placement_wire_rc" if mode == "placement" else "global_routing_rc"
        for edit in edits:
            target = edit.schema.config_target
            if not target or target.json_path[:1] != ("hold_stage",):
                continue
            key = edit.param
            if require_active and target.json_path[1] not in (active, "rc_mode"):
                raise SizerEditError(key, "parameter_not_applicable", f"inactive in {mode} mode")
        if active not in changes and "rc_mode" not in changes:
            return
        if mode == "placement":
            pair = placement_wire_rc(hold)
            if pair is None and require_active and active in changes:
                raise SizerEditError(key, "parameter_not_applicable", "wire RC pair absent")
        else:
            validate_global_routing_rc(hold.get(active, {}), stage="hold_stage")
    except SizerEditError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise SizerEditError(key, "invalid_parameter", str(exc)) from exc
