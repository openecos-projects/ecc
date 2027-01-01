from copy import deepcopy
from pathlib import Path
from typing import Any

from chipcompiler.data.flow.controls import canonical_key, normalize_geometry_layer
from chipcompiler.data.flow.status import read_flow_json
from chipcompiler.data.parameter import save_parameter
from chipcompiler.data.step_parameters import (
    ParameterStepError,
    check_parameter_step,
    is_step_scoped,
    split_step_key,
)
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.data.workspace.transaction import WorkspaceFileTransaction
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.rerun import invalidate_after, invalidate_from
from chipcompiler.engine.snapshot.store import (
    SNAPSHOT_FILENAME,
    STALE_SNAPSHOT_FILENAME,
    ensure_engineering_snapshot,
    invalidate_engineering_snapshot,
    refresh_engineering_snapshot,
)
from chipcompiler.engine.workspace.inspection import (
    _read_snapshot_metadata,
    check_placeopt_configuration,
    require_editable_flow,
)
from chipcompiler.engine.workspace.inspection import (
    read_workspace_configuration as read_workspace_configuration,
)
from chipcompiler.engine.workspace.inspection import (
    read_workspace_configuration_from_directory as read_workspace_configuration_from_directory,
)
from chipcompiler.params import (
    FLOORPLAN_MODE_PARAMS,
    display_key_for,
    knob_id_for,
    lookup_schema,
    unset_workspace_param,
    update_workspace_param_value,
    validate_schema_type,
    validate_value,
    workspace_param_default,
    workspace_param_step,
    workspace_param_value,
)

from ..macro_location_handoff import (
    prune_macro_location_after_write as _prune_macro_location_after_write,
)
from ..macro_location_handoff import (
    verify_published_macro_location as _verify_published_macro_location,
)
from ..parameter_steps import earliest_flow_step, edit_scope, require_flow_step, step_catalog
from .lifecycle import (
    WorkspaceLifecycleError,
    command_retry_matches,
    read_committed_workspace,
    request_revision,
    workspace_command_fingerprint,
    write_workspace_command,
)
from .projection import (
    build_workspace_configuration_projection as build_workspace_configuration_projection,
)


def update_workspace_configuration(
    target_directory: str | Path,
    expected_workspace_revision: int,
    configuration: object,
    workspace_bindings: object,
    command_id: str = "",
):
    target = Path(target_directory).expanduser().resolve()
    if not target.is_dir():
        raise WorkspaceLifecycleError("workspace_missing", f"Workspace not found: {target}")
    return _run_file_transaction(
        target,
        lambda: _update_workspace_configuration(
            target,
            expected_workspace_revision,
            configuration,
            workspace_bindings,
            command_id,
        ),
    )


def apply_workspace_parameters(
    target_directory: str | Path,
    expected_workspace_revision: int,
    sets: dict[str, object],
    unsets: tuple[str, ...],
    *,
    step_id: str | None = None,
    commit_step_output: bool = False,
    command_id: str = "",
    revision_pinned: bool = True,
):
    """Atomically apply and verify a validated batch of Workspace parameters."""
    target = Path(target_directory).expanduser().resolve()
    if not target.is_dir():
        raise WorkspaceLifecycleError("workspace_missing", f"Workspace not found: {target}")
    return _run_file_transaction(
        target,
        lambda: _apply_workspace_parameters(
            target,
            expected_workspace_revision,
            sets,
            unsets,
            step_id=step_id,
            commit_step_output=commit_step_output,
            command_id=command_id,
            revision_pinned=revision_pinned,
        ),
        step_id=step_id,
    )


def _published_output_step(step: str, first_step: str, touched: set[str]) -> str | None:
    # Pre-floorplan reads placements, but macro placement publishes them.
    if "macro.placements" in touched:
        return (
            StepEnum.MACRO_PLACEMENT.value
            if touched == {"macro.placements"} and str(step) == StepEnum.MACRO_PLACEMENT.value
            else None
        )
    return str(first_step) if str(step) == str(first_step) else None


def _canonical_patch(values: dict[str, object]) -> dict[str, object]:
    try:
        return normalize_geometry_layer(values)
    except ValueError as exc:
        raise WorkspaceLifecycleError("invalid_parameter", str(exc)) from exc


def _apply_workspace_parameters(
    target: Path,
    expected_workspace_revision: int,
    sets: dict[str, object],
    unsets: tuple[str, ...],
    *,
    step_id: str | None,
    commit_step_output: bool,
    command_id: str,
    revision_pinned: bool = True,
):
    sets = _canonical_patch(sets)
    unsets = tuple(map(canonical_key, unsets))
    set_keys = set(sets)
    unset_keys = set(unsets)
    if not set_keys and not unset_keys:
        raise WorkspaceLifecycleError("parameter_patch_empty", "At least one change is required")
    if len(unset_keys) != len(unsets) or set_keys & unset_keys:
        raise WorkspaceLifecycleError(
            "conflicting_parameter_patch", "Parameters cannot be repeated or set and unset"
        )
    fingerprint = workspace_command_fingerprint(
        "parameter_apply",
        {
            "sets": sets,
            "unsets": sorted(unset_keys),
            "stepId": step_id,
            "commitStepOutput": commit_step_output,
        },
        {},
        request_revision(expected_workspace_revision, pinned=revision_pinned),
    )
    if command_id and command_retry_matches(target, command_id, fingerprint):
        return read_committed_workspace(target)

    workspace = read_committed_workspace(target)
    require_editable_flow(workspace.flow.steps(), step_id)
    snapshot = ensure_engineering_snapshot(workspace)
    if snapshot["workspaceRevision"] != expected_workspace_revision:
        raise WorkspaceLifecycleError(
            "revision_conflict",
            "Workspace Revision does not match",
            {
                "expectedWorkspaceRevision": expected_workspace_revision,
                "actualWorkspaceRevision": snapshot["workspaceRevision"],
            },
        )

    allowed: set[str] | None = None
    step: str | None = None
    if step_id is not None:
        step, step_schemas = step_catalog(workspace, step_id)
        allowed = {schema.param for schema in step_schemas}

    schemas = {}
    scopes: dict[str, str | None] = {}
    identities: set[tuple[str | None, str]] = set()
    normalized_sets = {}
    affected_steps = []
    for parameter in (*sets, *unsets):
        # A key may name its step (``placement:place.target_density``).
        key_step, name = split_step_key(parameter)
        schema = lookup_schema(name)
        if schema is None or schema.pdk_target is not None:
            raise WorkspaceLifecycleError("unknown_parameter", f"Unknown parameter: {parameter}")
        scope = edit_scope(schema, parameter, key_step, step, allowed, identities)
        try:
            check_parameter_step(schema, scope if is_step_scoped(schema) else key_step)
            affected_step = workspace_param_step(schema, workspace, scope)
        except ParameterStepError as exc:
            raise WorkspaceLifecycleError(exc.code, str(exc)) from exc
        except ValueError as exc:
            raise WorkspaceLifecycleError("parameter_requires_refresh", str(exc)) from exc
        if affected_step is not None:
            require_flow_step(workspace, parameter, affected_step, step_value=scope is not None)
            affected_steps.append(affected_step)
        schemas[parameter] = schema
        scopes[parameter] = scope
    for parameter, value in sets.items():
        schema = schemas[parameter]
        normalized, type_error = validate_schema_type(value, schema)
        errors = [type_error] if type_error else _value_errors(workspace, normalized, schema)
        if parameter == "macro.placements" and isinstance(normalized, list):
            from chipcompiler.data.workspace.macro_location import validate_placements

            errors.extend(validate_placements(normalized))
        if errors:
            raise WorkspaceLifecycleError("invalid_parameter", str(errors[0]))
        normalized_sets[parameter] = normalized

    first_step = earliest_flow_step(workspace, affected_steps) if affected_steps else None
    touched = set_keys | unset_keys
    published_step = None
    if commit_step_output:
        if step is None or first_step is None:
            raise WorkspaceLifecycleError(
                "step_output_commit_requires_step",
                "commit_step_output requires parameters scoped to a Flow Step",
            )
        published_step = _published_output_step(step, first_step, touched)
        if published_step is None:
            raise WorkspaceLifecycleError(
                "step_output_scope_mismatch",
                "Published step output must belong to the selected Flow Step",
                {"step": step, "firstAffectedStep": first_step},
            )
        selected = next(
            (item for item in workspace.flow.steps() if item.get("name") == published_step),
            None,
        )
        if selected is None or selected.get("state") != StateEnum.Success.value:
            raise WorkspaceLifecycleError(
                "step_output_not_published",
                f"Flow Step output is not committed successfully: {published_step}",
                {"step": published_step, "state": selected.get("state") if selected else None},
            )

    mode_changing = any(
        schemas[parameter].param == "floorplan.io_placer.mode" for parameter in normalized_sets
    )
    changes = []
    for parameter, value in normalized_sets.items():
        schema, scope = schemas[parameter], scopes[parameter]
        if _should_apply_parameter(
            workspace, schema, value, scope=scope, mode_changing=mode_changing
        ):
            update_workspace_param_value(workspace, schema, value, step=scope)
            changes.append((schema, value))
    for parameter in unsets:
        restored = unset_workspace_param(workspace, schemas[parameter], scopes[parameter])
        if restored is not None:
            changes.append((schemas[parameter], restored[0]))

    if not changes:
        if commit_step_output and "macro.placements" in touched:
            _verify_published_macro_location(workspace)
        write_workspace_command(
            target,
            command_id,
            fingerprint,
            snapshot["workspaceId"],
            snapshot["workspaceRevision"],
        )
        return workspace
    check_placeopt_configuration(workspace, changes)
    if not save_parameter(workspace.parameters):
        raise OSError("Failed to save Workspace parameters")
    from chipcompiler.data.workspace.refresh import refresh_workspace_config
    from chipcompiler.storage.ledger.options import sync_flow_options_projection

    refresh_workspace_config(workspace)
    sync_flow_options_projection(workspace, persist=True)
    _prune_macro_location_after_write(workspace, set_keys)
    if commit_step_output and "macro.placements" in touched:
        _verify_published_macro_location(workspace)
    if first_step is None:
        updated = refresh_engineering_snapshot(
            workspace,
            workspace_id=snapshot["workspaceId"],
            cause="workspace.output_parameters_applied",
        )
        write_workspace_command(
            target,
            command_id,
            fingerprint,
            updated["workspaceId"],
            updated["workspaceRevision"],
        )
        return read_committed_workspace(target)
    if published_step is not None:
        invalidated = invalidate_after(EngineFlow(workspace), published_step)
        if invalidated:
            updated = invalidate_engineering_snapshot(
                workspace,
                workspace_id=snapshot["workspaceId"],
                cause="workspace.published_step_parameters_applied",
                first_invalidated_step=invalidated[0],
            )
        else:
            updated = refresh_engineering_snapshot(
                workspace,
                workspace_id=snapshot["workspaceId"],
                cause="workspace.published_step_parameters_applied",
            )
    else:
        invalidate_from(EngineFlow(workspace), first_step)
        updated = invalidate_engineering_snapshot(
            workspace,
            workspace_id=snapshot["workspaceId"],
            cause="workspace.parameters_applied",
            first_invalidated_step=first_step,
        )
    write_workspace_command(
        target,
        command_id,
        fingerprint,
        updated["workspaceId"],
        updated["workspaceRevision"],
    )
    return read_committed_workspace(target)


def _value_errors(workspace: Any, value: object, schema: Any) -> list[str]:
    """Range and choice errors of *value* under the Workspace's PDK family."""
    return validate_value(value, schema, workspace.pdk.name)


def _update_workspace_configuration(
    target: Path,
    expected_workspace_revision: int,
    configuration: object,
    workspace_bindings: object,
    command_id: str,
):
    if not isinstance(configuration, dict) or not isinstance(workspace_bindings, dict):
        raise WorkspaceLifecycleError(
            "workspace_spec_invalid", "Workspace configuration and bindings must be objects"
        )
    config = {str(key): value for key, value in configuration.items()}
    unknown_sections = config.keys() - {"design", "pdk", "parameters"}
    if unknown_sections:
        raise WorkspaceLifecycleError(
            "workspace_spec_invalid", f"Unknown configuration section: {min(unknown_sections)}"
        )
    if config.get("design") or config.get("pdk"):
        raise WorkspaceLifecycleError(
            "workspace_structure_change_requires_update",
            "Design and PDK changes require a structural Workspace Update",
        )
    requested = config.get("parameters", {})
    if not isinstance(requested, dict):
        raise WorkspaceLifecycleError("workspace_spec_invalid", "parameters must be an object")
    parameters = _canonical_patch({str(key): value for key, value in requested.items()})
    fingerprint = workspace_command_fingerprint(
        "configuration", config, workspace_bindings, expected_workspace_revision
    )
    if command_id and command_retry_matches(target, command_id, fingerprint):
        return read_committed_workspace(target)

    workspace = read_committed_workspace(target)
    require_editable_flow(workspace.flow.steps())
    current = ensure_engineering_snapshot(workspace)
    if current["workspaceRevision"] != expected_workspace_revision:
        raise WorkspaceLifecycleError(
            "revision_conflict",
            "Workspace Revision does not match",
            {
                "expectedWorkspaceRevision": expected_workspace_revision,
                "actualWorkspaceRevision": current["workspaceRevision"],
            },
        )

    mode_changing = "floorplan.io_placer.mode" in parameters
    changes = []
    for parameter, value in parameters.items():
        schema = lookup_schema(parameter)
        if schema is None or schema.pdk_target is not None:
            raise WorkspaceLifecycleError("unknown_parameter", f"Unknown parameter: {parameter}")
        normalized, type_error = validate_schema_type(value, schema)
        errors = [type_error] if type_error else _value_errors(workspace, normalized, schema)
        if errors:
            raise WorkspaceLifecycleError("invalid_parameter", str(errors[0]))
        if is_step_scoped(schema):
            raise WorkspaceLifecycleError(
                "parameter_step_required",
                f"{parameter} is set per step; update it through its step configuration",
            )
        if _should_apply_parameter(workspace, schema, normalized, mode_changing=mode_changing):
            update_workspace_param_value(workspace, schema, normalized)
            changes.append((schema, normalized))

    if not changes:
        write_workspace_command(
            target,
            command_id,
            fingerprint,
            current["workspaceId"],
            current["workspaceRevision"],
        )
        return workspace
    check_placeopt_configuration(workspace, changes)
    changed_schemas = [schema for schema, _ in changes]
    if not save_parameter(workspace.parameters):
        raise OSError("Failed to save Workspace parameters")
    from chipcompiler.data.workspace.refresh import refresh_workspace_config
    from chipcompiler.storage.ledger.options import sync_flow_options_projection

    refresh_workspace_config(workspace)
    sync_flow_options_projection(workspace, persist=True)
    _prune_macro_location_after_write(workspace, set(parameters))
    if changed_schemas and all(schema.output_only for schema in changed_schemas):
        updated = refresh_engineering_snapshot(
            workspace,
            workspace_id=current["workspaceId"],
            cause="workspace.output_configuration_updated",
        )
        write_workspace_command(
            target,
            command_id,
            fingerprint,
            updated["workspaceId"],
            updated["workspaceRevision"],
        )
        return read_committed_workspace(target)
    flow = EngineFlow(workspace)
    steps = workspace.flow.steps()
    if steps:
        invalidate_from(flow, str(steps[0]["name"]))
    updated = invalidate_engineering_snapshot(
        workspace,
        workspace_id=current["workspaceId"],
        cause="workspace.configuration_updated",
    )
    write_workspace_command(
        target,
        command_id,
        fingerprint,
        updated["workspaceId"],
        updated["workspaceRevision"],
    )
    return read_committed_workspace(target)


def read_step_configuration(workspace: Any, step_id: str) -> dict[str, Any]:
    step, schemas = step_catalog(workspace, step_id)
    snapshot = _read_snapshot_metadata(workspace)
    if not schemas:
        raise WorkspaceLifecycleError(
            "step_configuration_unavailable",
            f"Flow Step has no configurable parameters: {step}",
            {
                "workspaceId": snapshot["workspaceId"],
                "workspaceRevision": snapshot["workspaceRevision"],
            },
        )
    return {
        "step": step,
        "stepId": step,
        "parameters": [_public_parameter_record(workspace, schema, step) for schema in schemas],
        "workspaceId": snapshot["workspaceId"],
        "workspaceRevision": snapshot["workspaceRevision"],
    }


def read_step_configuration_from_directory(
    target_directory: str | Path,
    step_id: str,
) -> dict[str, Any]:
    workspace = read_committed_workspace(Path(target_directory).expanduser().resolve())
    return read_step_configuration(workspace, step_id)


def update_workspace_step_configuration(
    target_directory: str | Path,
    expected_workspace_revision: int,
    step_id: str,
    parameters: object,
    command_id: str = "",
):
    target = Path(target_directory).expanduser().resolve()
    if not target.is_dir():
        raise WorkspaceLifecycleError("workspace_missing", f"Workspace not found: {target}")
    return _run_file_transaction(
        target,
        lambda: _update_workspace_step_configuration(
            target,
            expected_workspace_revision,
            step_id,
            parameters,
            command_id,
        ),
        step_id=step_id,
    )


def _update_workspace_step_configuration(
    target: Path,
    expected_workspace_revision: int,
    step_id: str,
    parameters: object,
    command_id: str,
):
    if not isinstance(step_id, str) or not step_id.strip() or not isinstance(parameters, dict):
        raise WorkspaceLifecycleError(
            "workspace_spec_invalid", "Step identity and parameters object are required"
        )
    patch = _canonical_patch({str(key): value for key, value in parameters.items()})
    fingerprint = workspace_command_fingerprint(
        "step_configuration",
        {"stepId": step_id, "parameters": patch},
        {},
        expected_workspace_revision,
    )
    if command_id and command_retry_matches(target, command_id, fingerprint):
        return read_committed_workspace(target)

    workspace = read_committed_workspace(target)
    require_editable_flow(workspace.flow.steps(), step_id)
    snapshot = ensure_engineering_snapshot(workspace)
    if snapshot["workspaceRevision"] != expected_workspace_revision:
        raise WorkspaceLifecycleError(
            "revision_conflict",
            "Workspace Revision does not match",
            {
                "expectedWorkspaceRevision": expected_workspace_revision,
                "actualWorkspaceRevision": snapshot["workspaceRevision"],
            },
        )
    step, schemas = step_catalog(workspace, step_id)
    allowed = {schema.param: schema for schema in schemas}
    mode_changing = "floorplan.io_placer.mode" in patch
    changes = []
    for parameter, value in patch.items():
        schema = lookup_schema(parameter)
        if schema is None or schema.pdk_target is not None:
            raise WorkspaceLifecycleError("unknown_parameter", f"Unknown parameter: {parameter}")
        if parameter not in allowed:
            raise WorkspaceLifecycleError(
                "parameter_not_applicable",
                f"Parameter {parameter} is not configurable at {step}",
            )
        normalized, type_error = validate_schema_type(value, schema)
        errors = [type_error] if type_error else _value_errors(workspace, normalized, schema)
        if errors:
            raise WorkspaceLifecycleError("invalid_parameter", str(errors[0]))
        scope = step if is_step_scoped(schema) else None
        if _should_apply_parameter(
            workspace, schema, normalized, scope=scope, mode_changing=mode_changing
        ):
            update_workspace_param_value(workspace, schema, normalized, step=scope)
            changes.append((schema, normalized))

    if not changes:
        write_workspace_command(
            target,
            command_id,
            fingerprint,
            snapshot["workspaceId"],
            snapshot["workspaceRevision"],
        )
        return workspace
    check_placeopt_configuration(workspace, changes)
    changed_schemas = [schema for schema, _ in changes]
    if not save_parameter(workspace.parameters):
        raise OSError("Failed to save Workspace parameters")
    from chipcompiler.data.workspace.refresh import refresh_workspace_config
    from chipcompiler.storage.ledger.options import sync_flow_options_projection

    refresh_workspace_config(workspace)
    sync_flow_options_projection(workspace, persist=True)
    _prune_macro_location_after_write(workspace, set(patch))
    if changed_schemas and all(schema.output_only for schema in changed_schemas):
        updated = refresh_engineering_snapshot(
            workspace,
            workspace_id=snapshot["workspaceId"],
            cause="workspace.output_step_configuration_updated",
        )
        write_workspace_command(
            target,
            command_id,
            fingerprint,
            updated["workspaceId"],
            updated["workspaceRevision"],
        )
        return read_committed_workspace(target)
    # A workspace-wide value edited from this step's view may feed earlier steps.
    affected = [
        step,
        *(
            workspace_param_step(schema, workspace, step if is_step_scoped(schema) else None)
            for schema in changed_schemas
        ),
    ]
    first_step = earliest_flow_step(workspace, [name for name in affected if name is not None])
    invalidate_from(EngineFlow(workspace), first_step)
    updated = invalidate_engineering_snapshot(
        workspace,
        workspace_id=snapshot["workspaceId"],
        cause="workspace.step_configuration_updated",
        first_invalidated_step=first_step,
    )
    write_workspace_command(
        target,
        command_id,
        fingerprint,
        updated["workspaceId"],
        updated["workspaceRevision"],
    )
    return read_committed_workspace(target)


def _should_apply_parameter(
    workspace: Any,
    schema: Any,
    value: object,
    *,
    scope: str | None = None,
    mode_changing: bool = False,
) -> bool:
    """Preserve explicit mode-dependent overrides even when matching the pre-switch default."""
    return workspace_param_value(workspace, schema, step=scope) != value or (
        mode_changing and schema.param in FLOORPLAN_MODE_PARAMS
    )


def _public_parameter_record(workspace: Any, schema, step: str) -> dict[str, Any]:
    pdk = workspace.pdk.name
    record = {
        "param": schema.param,
        "type": schema.type,
        "value": workspace_param_value(
            workspace, schema, step=step if is_step_scoped(schema) else None
        ),
        "default": deepcopy(workspace_param_default(workspace, schema)),
        "applies": schema.applies,
        **({"output_only": True} if schema.output_only else {}),
        "description": schema.description,
        "display_key": display_key_for(schema.param),
        "knob_id": knob_id_for(schema.param),
    }
    for field in ("range", "choices", "unit"):
        value = schema.choices_for(pdk) if field == "choices" else getattr(schema, field)
        if value is not None:
            record[field] = list(value) if isinstance(value, tuple) else value
    return record


def _run_file_transaction(target: Path, apply, *, step_id: str | None = None):
    # Even opening a transaction creates a lock and rollback files. Check before
    # opening it, then recheck the committed workspace under the writer lock.
    ledger = read_flow_json(str(target))
    require_editable_flow(ledger.get("steps", []) if isinstance(ledger, dict) else [], step_id)
    transaction = WorkspaceFileTransaction.begin(target, _workspace_file_paths(target))
    try:
        result = apply()
        transaction.commit()
        return result
    except BaseException:
        transaction.rollback()
        raise


def _workspace_file_paths(target: Path) -> list[Path]:
    paths = [
        target / "home" / "params.toml",
        target / "home" / "flow.json",
        target / "home" / SNAPSHOT_FILENAME,
        target / "home" / STALE_SNAPSHOT_FILENAME,
        target / "home" / "workspace-commands.json",
        target / "config" / "io_cell_definition.json",
    ]
    paths.extend(path for key, path in workspace_config_paths(target).items() if key != "dir")
    return paths
