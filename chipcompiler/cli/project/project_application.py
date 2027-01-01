"""Atomic Project configuration and manifest-summary application."""

import json
import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.cli.project.config import (
    ProjectConfig,
    load_project_config,
    resolve_pdk_root,
    validate_project_config,
)
from chipcompiler.cli.project.param_edit import parameter_location, set_parameter, unset_parameter
from chipcompiler.cli.project.params import unsupported_native_parameter
from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.data.flow.controls import MODE_PARAM, SNAPSHOT_ALIAS, normalize_geometry_layer
from chipcompiler.engine.workspace.reconcile import (
    reconcile_orphan_workspace,
    reconcile_workspace_state,
    recover_missing_workspace_refresh_exchange,
)
from chipcompiler.params import parse_value, validate_value
from chipcompiler.project.config.fields import (
    lookup_project_field,
    parse_project_field_values,
    update_design_rtl_list,
)
from chipcompiler.project.manifest_write import (
    base_design_from_config,
    manifest_lock,
    update_manifest_locked,
)
from chipcompiler.project.records.manifest import CONFIG_FILENAME, load_manifest
from chipcompiler.project.registration.errors import ProjectApplicationError
from chipcompiler.utility.file import write_bytes_atomic, write_text_atomic


@dataclass(frozen=True)
class ProjectReconcileReport:
    repairs: tuple[str, ...] = ()
    busy: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


def apply_project(
    project_dir: str | Path,
    *,
    sets: tuple[str, ...],
    unsets: tuple[str, ...],
    add_rtl: tuple[str, ...],
    remove_rtl: tuple[str, ...],
    blocking: bool = True,
    validate: bool = True,
) -> tuple[str, ...]:
    changed, _cfg = apply_project_with_config(
        project_dir,
        sets=sets,
        unsets=unsets,
        add_rtl=add_rtl,
        remove_rtl=remove_rtl,
        blocking=blocking,
        validate=validate,
    )
    return changed


def apply_project_with_config(
    project_dir: str | Path,
    *,
    sets: tuple[str, ...],
    unsets: tuple[str, ...],
    add_rtl: tuple[str, ...],
    remove_rtl: tuple[str, ...],
    blocking: bool = True,
    validate: bool = True,
) -> tuple[tuple[str, ...], ProjectConfig]:
    project = Path(project_dir).expanduser().resolve()
    config_path = project / CONFIG_FILENAME
    if not any((sets, unsets, add_rtl, remove_rtl)):
        raise ProjectApplicationError("project_patch_empty", "At least one change is required")
    parsed_sets = _parse_sets(sets)
    _validate_conflicts(parsed_sets, unsets, add_rtl, remove_rtl)
    with manifest_lock(project, blocking=blocking):
        try:
            original_bytes = config_path.read_bytes()
            original = original_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ProjectApplicationError("config_error", str(exc)) from exc
        load_manifest(str(project))
        updated, changed = _apply_text(
            original,
            parsed_sets=parsed_sets,
            unsets=unsets,
            add_rtl=add_rtl,
            remove_rtl=remove_rtl,
        )
        pdk_override_keys = tuple(
            key for key, _raw in parsed_sets if _edit_location(key)[0] == "pdk.overrides"
        )
        cfg = _validate_text(
            project,
            updated,
            validate=validate,
            pdk_override_keys=pdk_override_keys,
        )
        try:
            if updated != original:
                write_text_atomic(str(config_path), updated)
            if not _update_summary_locked(project, cfg):
                raise OSError("Project Manifest update failed")
        except BaseException as exc:
            try:
                write_bytes_atomic(config_path, original_bytes)
            except OSError as rollback_error:
                raise ProjectApplicationError(
                    "project_rollback_failed",
                    f"{exc}; rollback failed: {rollback_error}",
                ) from rollback_error
            if isinstance(exc, ProjectApplicationError):
                raise
            raise ProjectApplicationError("project_apply_failed", str(exc)) from exc
    return tuple(changed), cfg


def reconcile_project_summary(project_dir: str | Path, *, blocking: bool) -> bool:
    project = Path(project_dir).expanduser().resolve()
    config_path = project / CONFIG_FILENAME
    with manifest_lock(project, blocking=blocking):
        load_manifest(str(project))
        cfg = load_project_config(str(config_path))
        errors = validate_project_config(cfg)
        if errors:
            raise ProjectApplicationError("invalid_project_config", errors[0])
        before = load_manifest(str(project)).base_design
        # Project reconciliation must not silently bind a fresh project to a
        # host PDK environment before the user declares a project root.
        pdk_root = resolve_pdk_root(cfg) if cfg.pdk_root else ""
        expected = base_design_from_config(cfg, pdk_root)
        if before == expected:
            return False
        if not _update_summary_locked(project, cfg):
            raise ProjectApplicationError("project_reconcile_failed", "Manifest update failed")
        return True


def reconcile_project_state(project_dir: str | Path, *, blocking: bool) -> ProjectReconcileReport:
    """Repair provable Project and Workspace intermediate states."""
    project = Path(project_dir).expanduser().resolve()
    repairs: list[str] = []
    busy: list[str] = []
    errors: list[str] = []
    try:
        if reconcile_project_summary(project, blocking=blocking):
            repairs.append("base_design")
    except ProjectApplicationError as exc:
        # ``ecc init`` deliberately creates a Project before the user chooses
        # a PDK.  Its manifest is already usable by Project Management, and
        # structural recovery below must remain available in that state.
        if exc.code != "invalid_project_config" or str(exc) != "pdk.root is required":
            raise

    manifest = load_manifest(str(project), blocking=blocking)
    for entry in manifest.workspaces:
        workspace = Path(entry.workspace_path).resolve()
        if not workspace.is_dir() or workspace.is_symlink():
            try:
                from chipcompiler.utility.workspace_lock import workspace_lock

                with workspace_lock(workspace, blocking=blocking):
                    if recover_missing_workspace_refresh_exchange(
                        project, entry.workspace_id, workspace, blocking=blocking
                    ):
                        repairs.append(f"refresh_exchange:{entry.workspace_id}")
            except BlockingIOError:
                busy.append(entry.workspace_id)
                continue
            except Exception as exc:
                errors.append(f"{entry.workspace_id}: {exc}")
                continue
            if not workspace.is_dir() or workspace.is_symlink():
                errors.append(f"{entry.workspace_id}: workspace directory is unavailable")
                continue
        try:
            reconcile_workspace_state(
                project,
                entry.workspace_id,
                workspace,
                blocking=blocking,
                repairs=repairs,
            )
        except BlockingIOError:
            busy.append(entry.workspace_id)
        except ProjectApplicationError as exc:
            if exc.code == "runtime_process_inconsistent":
                # A live runtime process owns this Workspace even when the
                # sibling lock is momentarily acquirable (for example a
                # fresh CLI run between lock windows): recovery must not
                # touch it, and readers like ECOS Studio must keep opening
                # the Workspace read-only instead of failing reconcile.
                busy.append(entry.workspace_id)
            else:
                errors.append(f"{entry.workspace_id}: {exc}")
        except Exception as exc:
            errors.append(f"{entry.workspace_id}: {exc}")

    registered_paths = {Path(entry.workspace_path).resolve() for entry in manifest.workspaces}
    for candidate in project.iterdir():
        if (
            candidate.name.startswith(".")
            or candidate in registered_paths
            or candidate.is_symlink()
            or not candidate.is_dir()
            or not (candidate / "home" / "engineering-snapshot.json").is_file()
        ):
            continue
        try:
            workspace_id = reconcile_orphan_workspace(project, candidate, blocking=blocking)
            if workspace_id is not None:
                repairs.append(f"orphan_workspace:{workspace_id}")
        except BlockingIOError:
            busy.append(candidate.name)
        except Exception as exc:
            errors.append(f"{candidate.name}: {exc}")

    from chipcompiler.engine.workspace.management import reconcile_workspace_deletes

    try:
        repairs.extend(reconcile_workspace_deletes(project, blocking=blocking))
    except BlockingIOError:
        busy.append("delete_staging")
    except Exception as exc:
        errors.append(f"delete_staging: {exc}")
    return ProjectReconcileReport(tuple(repairs), tuple(busy), tuple(errors))


def select_qor_baseline(project_dir: str | Path, workspace_id: str, reason: str) -> None:
    from chipcompiler.project.registration.manifest import project_manifest_mutator

    project = Path(project_dir).expanduser().resolve()
    mutation = {
        "type": "select_qor_baseline",
        "workspace_id": workspace_id,
        "reason": reason,
    }
    with manifest_lock(project):
        if not update_manifest_locked(project, project_manifest_mutator(project, mutation)):
            raise ProjectApplicationError(
                "project_manifest_update_failed", "Manifest update failed"
            )


def _edit_location(key: str) -> tuple[str, str]:
    """Canonical ``(table, name)`` TOML target for conflict checks, or ``("", key)`` if unknown."""
    field = lookup_project_field(key)
    if field is not None:
        return field.table, field.name
    from chipcompiler.data.step_parameters import parse_step_key

    step, schema, error = parse_step_key(key)
    if schema is not None and error is None:
        return parameter_location(schema, step)
    return "", key


def _parse_sets(values: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    parsed = []
    seen_locations: set[tuple[str, str]] = set()
    geometry = {}
    for value in values:
        key, separator, raw = value.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ProjectApplicationError("invalid_project_patch", f"Invalid --set: {value}")
        if key in (MODE_PARAM, SNAPSHOT_ALIAS):
            if key in geometry:
                raise ProjectApplicationError(
                    "duplicate_project_key", f"Duplicate key: {key}", key=key
                )
            _, schema = _parameter_key(key)
            assert schema is not None
            try:
                geometry[key] = parse_value(raw, schema)
                mode = normalize_geometry_layer(geometry)[MODE_PARAM]
            except ValueError as exc:
                raise ProjectApplicationError("invalid_value", str(exc), key=key) from exc
            if len(geometry) == 2:
                continue
            key, raw = MODE_PARAM, str(mode)
        location = _edit_location(key)
        if location in seen_locations:
            raise ProjectApplicationError("duplicate_project_key", f"Duplicate key: {key}", key=key)
        seen_locations.add(location)
        parsed.append((key, raw))
    return tuple(parsed)


def _validate_conflicts(
    sets: tuple[tuple[str, str], ...],
    unsets: tuple[str, ...],
    add_rtl: tuple[str, ...],
    remove_rtl: tuple[str, ...],
) -> None:
    set_locations = {_edit_location(key): key for key, _value in sets}
    unset_locations: dict[tuple[str, str], str] = {}
    for key in unsets:
        location = _edit_location(key)
        if location in unset_locations:
            raise ProjectApplicationError(
                "conflicting_project_patch", "Set/unset conflict", key=key
            )
        unset_locations[location] = key
    conflict_locations = set(set_locations) & set(unset_locations)
    if conflict_locations:
        key = min(set_locations[loc] for loc in conflict_locations)
        raise ProjectApplicationError("conflicting_project_patch", "Set/unset conflict", key=key)
    if (("design", "rtl") in set_locations or ("design", "rtl") in unset_locations) and (
        add_rtl or remove_rtl
    ):
        raise ProjectApplicationError(
            "conflicting_project_patch", "design.rtl set/unset conflicts with add/remove"
        )
    overlap = set(add_rtl) & set(remove_rtl)
    if overlap:
        raise ProjectApplicationError(
            "conflicting_project_patch", f"RTL appears in add and remove: {min(overlap)}"
        )


def _pdk_name(text: str) -> str | None:
    """The ``[pdk] name`` declared in *text*, for PDK-specific parameter choices."""
    import tomllib

    try:
        table = tomllib.loads(text).get("pdk")
    except tomllib.TOMLDecodeError:
        return None
    name = table.get("name") if isinstance(table, dict) else None
    return name if isinstance(name, str) and name else None


def _batch_pdk(text: str, parsed_sets: tuple[tuple[str, str], ...]) -> str | None:
    """The PDK family the batch ends with: its last ``pdk.name`` set, else the text's."""
    declared = [raw for key, raw in parsed_sets if key == "pdk.name" and raw]
    return declared[-1] if declared else _pdk_name(text)


def _parameter_key(key: str):
    """``(step, schema)`` of a parameter key, ``<step>:``-qualified for a step value."""
    from chipcompiler.data.step_parameters import parse_step_key

    step, schema, error = parse_step_key(key)
    if schema is not None and error is not None:
        code = "parameter_step_required" if step is None else "parameter_not_applicable"
        raise ProjectApplicationError(code, error, key=key)
    return step, schema


def _apply_text(
    text: str,
    *,
    parsed_sets: tuple[tuple[str, str], ...],
    unsets: tuple[str, ...],
    add_rtl: tuple[str, ...],
    remove_rtl: tuple[str, ...],
) -> tuple[str, list[str]]:
    changed: list[str] = []
    updated = text
    # A batch may set pdk.name together with PDK-specific choices, in any order.
    pdk = _batch_pdk(text, parsed_sets)
    for key, raw in parsed_sets:
        field = lookup_project_field(key)
        step, schema = _parameter_key(key) if field is None else (None, None)
        if field is not None:
            value = _parse_field_value(field, raw)
            try:
                updated = set_scoped_key(updated, field.table, field.name, value)
            except ValueError as exc:
                raise ProjectApplicationError("invalid_project_config", str(exc), key=key) from exc
        elif schema is not None:
            if unsupported_native_parameter(schema):
                raise ProjectApplicationError(
                    "unsupported_native_parameter",
                    f"Unsupported PlaceOpt parameter: {key}",
                    key=key,
                )
            try:
                value = parse_value(raw, schema)
            except ValueError as exc:
                raise ProjectApplicationError("invalid_value", str(exc), key=key) from exc
            errors = validate_value(value, schema, pdk)
            if errors:
                raise ProjectApplicationError("invalid_value", errors[0], key=key)
            try:
                updated = set_parameter(updated, schema, value, step)
            except ValueError as exc:
                raise ProjectApplicationError("invalid_project_config", str(exc), key=key) from exc
        else:
            raise ProjectApplicationError("unknown_project_field", f"Unknown key: {key}", key=key)
        changed.append(key)
    for key in unsets:
        field = lookup_project_field(key)
        step, schema = _parameter_key(key) if field is None else (None, None)
        if field is not None:
            try:
                result = remove_scoped_key(updated, field.table, field.name)
            except ValueError as exc:
                raise ProjectApplicationError("invalid_project_config", str(exc), key=key) from exc
        elif schema is not None:
            try:
                result = unset_parameter(updated, schema, step)
            except ValueError as exc:
                raise ProjectApplicationError("invalid_project_config", str(exc), key=key) from exc
        else:
            raise ProjectApplicationError("unknown_project_field", f"Unknown key: {key}", key=key)
        if result is not None:
            updated = result
        changed.append(key)
    if add_rtl or remove_rtl:
        try:
            data = tomllib.loads(updated)
        except tomllib.TOMLDecodeError as exc:
            raise ProjectApplicationError("invalid_project_config", str(exc)) from exc
        try:
            result = update_design_rtl_list(data, add=add_rtl, remove=remove_rtl)
            updated = set_scoped_key(updated, "design", "rtl", result)
        except ValueError as exc:
            raise ProjectApplicationError(
                "invalid_project_config", str(exc), key="design.rtl"
            ) from exc
        changed.append("design.rtl")
    return updated, changed


def _parse_field_value(field, raw: str) -> object:
    if field.list_value:
        from chipcompiler.project.config.fields import validate_project_field_value

        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProjectApplicationError("invalid_project_value", str(exc), key=field.key) from exc
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ProjectApplicationError(
                "invalid_project_value", f"{field.key} requires a JSON string array", key=field.key
            )
        try:
            return validate_project_field_value(field, value)
        except ValueError as exc:
            raise ProjectApplicationError("invalid_project_value", str(exc), key=field.key) from exc
    try:
        return parse_project_field_values(field, (raw,))
    except ValueError as exc:
        raise ProjectApplicationError("invalid_project_value", str(exc), key=field.key) from exc


def _validate_text(
    project: Path,
    text: str,
    *,
    validate: bool = True,
    pdk_override_keys: tuple[str, ...] = (),
):
    descriptor, name = tempfile.mkstemp(prefix=".ecc.toml.validate-", dir=project)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        cfg = load_project_config(name)
        if cfg._toml_error:
            raise ProjectApplicationError(
                "invalid_project_config", f"malformed ecc.toml: {cfg._toml_error}"
            )
        # The temporary file is in the Project root, so relative paths resolve identically.
        if validate:
            errors = validate_project_config(cfg)
            if errors:
                raise ProjectApplicationError("invalid_project_config", errors[0])
        elif pdk_override_keys:
            from chipcompiler.cli.project.config import (
                _validate_pdk_contents,
                resolve_pdk_overrides,
            )

            problem = _validate_pdk_contents(
                cfg.pdk_name,
                resolve_pdk_root(cfg),
                resolve_pdk_overrides(cfg),
            )
            if problem:
                raise ProjectApplicationError(
                    "invalid_project_value", problem, key=pdk_override_keys[0]
                )
        cfg.config_path = str(project / CONFIG_FILENAME)
        cfg.project_dir = str(project)
        return cfg
    finally:
        Path(name).unlink(missing_ok=True)


def _update_summary_locked(project: Path, cfg) -> bool:
    pdk_root = resolve_pdk_root(cfg) if cfg.pdk_root else ""
    base_design = base_design_from_config(cfg, pdk_root)

    def mutate(document: dict) -> None:
        document["design_name"] = cfg.design_name
        document["base_design"] = base_design

    return update_manifest_locked(project, mutate)
