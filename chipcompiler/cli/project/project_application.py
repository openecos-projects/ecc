"""Atomic Project configuration and manifest-summary application."""

import json
import os
import shutil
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
from chipcompiler.cli.project.config_fields import (
    lookup_project_field,
    parse_project_field_values,
    update_design_rtl_list,
)
from chipcompiler.cli.project.param_edit import parameter_location, set_parameter, unset_parameter
from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.params import parse_value, validate_value
from chipcompiler.project.manifest import CONFIG_FILENAME, load_manifest
from chipcompiler.project.manifest_write import (
    base_design_from_config,
    manifest_lock,
    update_manifest_locked,
)
from chipcompiler.project.retention import is_intentionally_unregistered
from chipcompiler.utility.file import write_bytes_atomic, write_text_atomic


class ProjectApplicationError(RuntimeError):
    def __init__(self, code: str, message: str, *, key: str | None = None):
        super().__init__(message)
        self.code = code
        self.key = key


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
                    if _recover_missing_workspace_refresh_exchange(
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
            _reconcile_workspace_state(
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
            workspace_id = _reconcile_orphan_workspace(project, candidate, blocking=blocking)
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


def _reconcile_orphan_workspace(project: Path, candidate: Path, *, blocking: bool) -> str | None:
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.lifecycle import (
        WorkspaceLifecycleError,
        workspace_command_fingerprint,
    )
    from chipcompiler.project.api import project_manifest_mutator
    from chipcompiler.utility.workspace_lock import workspace_lock

    initial_stat = candidate.stat(follow_symlinks=False)
    with workspace_lock(candidate, blocking=blocking):
        if candidate.is_symlink() or not candidate.is_dir():
            raise WorkspaceLifecycleError(
                "workspace_orphan_unsafe", "Workspace path changed during reconcile"
            )
        if not os.path.samestat(initial_stat, candidate.stat(follow_symlinks=False)):
            raise WorkspaceLifecycleError(
                "workspace_orphan_unsafe", "Workspace identity changed during reconcile"
            )
        manifest = load_manifest(str(project), blocking=blocking)
        if is_intentionally_unregistered(manifest.raw, candidate):
            return None
        snapshot = read_engineering_snapshot_from_directory(candidate)
        try:
            ledger = json.loads(
                (candidate / "home" / "workspace-commands.json").read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkspaceLifecycleError(
                "workspace_orphan_unproven", "Workspace command ledger is unavailable"
            ) from exc
        commands = ledger.get("commands") if isinstance(ledger, dict) else None
        if (
            not isinstance(ledger, dict)
            or ledger.get("schemaVersion") != 1
            or not isinstance(commands, dict)
        ):
            raise WorkspaceLifecycleError(
                "workspace_orphan_unproven", "Workspace command ledger is invalid"
            )
        matches = []
        for command_id, record in commands.items():
            metadata = record.get("metadata") if isinstance(record, dict) else None
            if not isinstance(command_id, str) or not isinstance(metadata, dict):
                continue
            operation = metadata.get("operation")
            workspace_id = metadata.get("workspaceId")
            request = metadata.get("request")
            if (
                operation not in {"create", "derive"}
                or metadata.get("projectId") != manifest.project_id
                or workspace_id != candidate.name
                or not isinstance(request, dict)
                or Path(str(metadata.get("workspacePath", ""))).resolve() != candidate
            ):
                continue
            expected_revision = metadata.get("expectedRevision")
            if expected_revision is not None and (
                not isinstance(expected_revision, int) or isinstance(expected_revision, bool)
            ):
                continue
            expected = workspace_command_fingerprint(
                operation,
                request,
                None,
                expected_revision if operation == "create" else None,
            )
            if record.get("fingerprint") != expected or record.get("result") != {
                "workspaceId": snapshot["workspaceId"],
                "workspaceRevision": snapshot["workspaceRevision"],
            }:
                continue
            matches.append((workspace_id, operation, metadata, request))
        if len(matches) != 1:
            raise WorkspaceLifecycleError(
                "workspace_orphan_unproven",
                "Workspace has no unique matching create/derive command",
            )
        workspace_id, operation, metadata, request = matches[0]
        mutation = {
            "type": "register_workspace",
            "workspace_id": workspace_id,
            "workspace_path": str(candidate),
        }
        if operation == "derive":
            source_id = metadata.get("sourceWorkspaceId")
            source = manifest.find_workspace(source_id) if isinstance(source_id, str) else None
            if (
                source is None
                or Path(source.workspace_path).resolve()
                != Path(str(request.get("directory", ""))).resolve()
                or Path(str(request.get("targetDirectory", ""))).resolve() != candidate
            ):
                raise WorkspaceLifecycleError(
                    "workspace_orphan_unproven", "Derived Workspace source does not match"
                )
            source_step = request.get("resetFromStep")
            mutation.update(
                {
                    "source_workspace_id": source_id,
                    "branch_from": {
                        "source_workspace_id": source_id,
                        **(
                            {"source_step": source_step}
                            if isinstance(source_step, str) and source_step
                            else {}
                        ),
                    },
                }
            )
        with manifest_lock(project, blocking=blocking):
            current = load_manifest(str(project))
            if current.project_id != manifest.project_id:
                raise WorkspaceLifecycleError(
                    "workspace_identity_changed", "Project identity changed during reconcile"
                )
            if not update_manifest_locked(project, project_manifest_mutator(project, mutation)):
                raise WorkspaceLifecycleError(
                    "project_manifest_update_failed", "Project Manifest update failed"
                )
        return workspace_id


def _reconcile_workspace_state(
    project: Path,
    workspace_id: str,
    workspace: Path,
    *,
    blocking: bool,
    repairs: list[str],
) -> None:
    from chipcompiler.data import recover_workspace_file_transaction
    from chipcompiler.engine.interrupted_run import recover_interrupted_run
    from chipcompiler.project.runtime_processes import (
        RuntimeProcessError,
        identity_is_live,
        validate_runtime_entry,
        write_run_result,
    )
    from chipcompiler.utility.workspace_lock import workspace_lock

    with workspace_lock(workspace, blocking=blocking):
        current = load_manifest(str(project), blocking=blocking)
        current_entry = current.find_workspace(workspace_id)
        if current_entry is None or Path(current_entry.workspace_path).resolve() != workspace:
            raise ProjectApplicationError(
                "workspace_identity_changed", "Workspace registration changed during reconcile"
            )
        if _reconcile_workspace_refresh_exchange(
            project, workspace_id, workspace, blocking=blocking
        ):
            repairs.append(f"refresh_exchange:{workspace_id}")
        recover_workspace_file_transaction(workspace)
        raw_processes = current.raw.get("runtime_processes", {})
        raw_entry = raw_processes.get(workspace_id) if isinstance(raw_processes, dict) else None
        if raw_entry is None:
            recovered = recover_interrupted_run(workspace, run_id=None, allow_markerless=True)
            if recovered:
                repairs.append(f"orphan_flow:{workspace_id}")
            return
        try:
            process = validate_runtime_entry(raw_entry)
        except RuntimeProcessError:
            process = None
        if process is not None and identity_is_live(process):
            raise ProjectApplicationError(
                "runtime_process_inconsistent",
                "Live runtime process does not hold the Workspace lock",
            )
        recovered = recover_interrupted_run(
            workspace,
            run_id=process["run_id"] if process is not None else None,
            allow_markerless=process is None,
        )
        if process is not None:
            write_run_result(workspace, workspace_id, process, "interrupted")
        _remove_runtime_entry(project, workspace_id, raw_entry, blocking=blocking)
        repairs.append(f"runtime:{workspace_id}")
        if recovered:
            repairs.append(f"interrupted_flow:{workspace_id}")


def _reconcile_workspace_refresh_exchange(
    project: Path, workspace_id: str, workspace: Path, *, blocking: bool
) -> bool:
    """Recover one provable Workspace refresh exchange while its lock is held."""
    from chipcompiler.engine.snapshot.store import (
        SNAPSHOT_FILENAME,
        read_engineering_snapshot_file,
        read_engineering_snapshot_from_directory,
    )
    from chipcompiler.engine.workspace.backup import refresh_staging_siblings
    from chipcompiler.engine.workspace.lifecycle import (
        PENDING_REFRESH_SNAPSHOT,
        WorkspaceLifecycleError,
        exchange_directories,
    )

    candidates = refresh_staging_siblings(workspace)
    if not candidates:
        return False
    if len(candidates) != 1:
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_ambiguous",
            "Multiple refresh staging directories match the Workspace",
        )
    staging = candidates[0]
    if staging.is_symlink() or not staging.is_dir() or workspace.is_symlink():
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unsafe",
            "Refresh staging must be a direct, non-symlink sibling directory",
        )
    target_snapshot = read_engineering_snapshot_from_directory(workspace)
    published = staging / "home" / SNAPSHOT_FILENAME
    pending = staging / "home" / PENDING_REFRESH_SNAPSHOT
    if (
        not published.exists()
        and not published.is_symlink()
        and pending.is_file()
        and not pending.is_symlink()
        and not staging.name.endswith(".exchange-old")
    ):
        pending_snapshot = read_engineering_snapshot_file(pending)
        if (
            pending_snapshot["workspaceId"] == target_snapshot["workspaceId"]
            and pending_snapshot["workspaceRevision"] == target_snapshot["workspaceRevision"] + 1
        ):
            _require_refresh_command_proof(
                staging, pending_snapshot, target_snapshot["workspaceRevision"]
            )
            shutil.rmtree(staging)
            return True
    staging_snapshot = read_engineering_snapshot_from_directory(staging)
    if target_snapshot["workspaceId"] != staging_snapshot["workspaceId"]:
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unproven",
            "Refresh staging Workspace identity does not match",
        )
    target_revision = target_snapshot["workspaceRevision"]
    staging_revision = staging_snapshot["workspaceRevision"]
    if staging_revision == target_revision + 1:
        retain_backup = _require_refresh_command_proof(staging, staging_snapshot, target_revision)
        exchange_directories(workspace, staging)
    elif target_revision == staging_revision + 1:
        retain_backup = _require_refresh_command_proof(workspace, target_snapshot, staging_revision)
    else:
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unproven",
            "Refresh staging revisions do not form one committed update",
        )
    _complete_reconciled_refresh(
        project, workspace_id, workspace, staging, retain_backup=retain_backup, blocking=blocking
    )
    return True


def _recover_missing_workspace_refresh_exchange(
    project: Path, workspace_id: str, workspace: Path, *, blocking: bool
) -> bool:
    """Roll forward the portable exchange state after its first rename."""
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.backup import refresh_staging_siblings
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError

    if workspace.exists() or workspace.is_symlink():
        return False
    candidates = refresh_staging_siblings(workspace)
    if not candidates:
        return False
    backups = [candidate for candidate in candidates if candidate.name.endswith(".exchange-old")]
    staged = [candidate for candidate in candidates if not candidate.name.endswith(".exchange-old")]
    if len(backups) != 1 or len(staged) != 1 or backups[0] != Path(f"{staged[0]}.exchange-old"):
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_ambiguous",
            "Portable refresh exchange evidence is incomplete or ambiguous",
        )
    staging, backup = staged[0], backups[0]
    if staging.is_symlink() or backup.is_symlink():
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unsafe",
            "Refresh exchange directories must not be symlinks",
        )
    updated = read_engineering_snapshot_from_directory(staging)
    previous = read_engineering_snapshot_from_directory(backup)
    if (
        updated["workspaceId"] != previous["workspaceId"]
        or updated["workspaceRevision"] != previous["workspaceRevision"] + 1
    ):
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unproven",
            "Portable refresh exchange revisions or identity do not match",
        )
    retain_backup = _require_refresh_command_proof(staging, updated, previous["workspaceRevision"])
    os.rename(staging, workspace)
    _complete_reconciled_refresh(
        project, workspace_id, workspace, backup, retain_backup=retain_backup, blocking=blocking
    )
    return True


def _complete_reconciled_refresh(
    project: Path,
    workspace_id: str,
    workspace: Path,
    replaced: Path,
    *,
    retain_backup: bool,
    blocking: bool,
) -> None:
    from chipcompiler.engine.workspace.backup import complete_refresh_exchange
    from chipcompiler.project.api import project_manifest_mutator, workspace_backup_registration

    # External workspaces can keep their backup beside the original, outside
    # the Project's archive-entry namespace.
    if not retain_backup or not workspace.is_relative_to(project):
        complete_refresh_exchange(replaced, workspace, retain_backup=retain_backup)
        return
    with manifest_lock(project, blocking=blocking):
        entry = load_manifest(str(project)).find_workspace(workspace_id)
        if entry is None or Path(entry.workspace_path) != workspace:
            raise ProjectApplicationError(
                "workspace_identity_changed", "Workspace registration changed during reconcile"
            )
        backup = complete_refresh_exchange(replaced, workspace, retain_backup=True)
        assert backup is not None

        def mutate(document: dict) -> None:
            project_manifest_mutator(
                project, workspace_backup_registration(backup, source_workspace_id=workspace_id)
            )(document)
            project_manifest_mutator(
                project,
                {
                    "type": "repoint_generation_pointers",
                    "replaced_workspace_id": workspace_id,
                    "backup_workspace_id": backup.name,
                },
            )(document)

        try:
            if not update_manifest_locked(project, mutate):
                raise OSError("Project Manifest update failed")
        except (OSError, ValueError):
            backup.rename(replaced)
            raise


def _require_refresh_command_proof(
    updated_workspace: Path, snapshot: dict, source_revision: int
) -> bool:
    from chipcompiler.engine.workspace.lifecycle import (
        WorkspaceLifecycleError,
        request_revision,
        workspace_command_fingerprint,
    )

    try:
        ledger = json.loads(
            (updated_workspace / "home" / "workspace-commands.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unproven",
            "Refresh staging command ledger is unavailable",
        ) from exc
    commands = ledger.get("commands") if isinstance(ledger, dict) else None
    if (
        not isinstance(ledger, dict)
        or ledger.get("schemaVersion") != 1
        or not isinstance(commands, dict)
    ):
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unproven",
            "Refresh staging command ledger is invalid",
        )
    expected_result = {
        "workspaceId": snapshot["workspaceId"],
        "workspaceRevision": snapshot["workspaceRevision"],
    }
    matches = []
    for record in commands.values():
        if not isinstance(record, dict) or record.get("result") != expected_result:
            continue
        metadata = record.get("metadata")
        request = metadata.get("request") if isinstance(metadata, dict) else None
        if (
            not isinstance(metadata, dict)
            or metadata.get("operation") != "update"
            or metadata.get("expectedRevision") != source_revision
            or not isinstance(metadata.get("retainBackup", True), bool)
            or not isinstance(request, dict)
            or set(request) != {"workspaceSpec", "workspaceBindings"}
        ):
            continue
        # A request that named no revision is fingerprinted without one; a
        # ledger written before that distinction existed is always pinned.
        pinned = metadata.get("revisionPinned", True) is not False
        expected = workspace_command_fingerprint(
            "update",
            request["workspaceSpec"],
            request["workspaceBindings"],
            request_revision(source_revision, pinned=pinned),
        )
        if record.get("fingerprint") == expected:
            # Older ledgers did not record the user's backup preference.
            matches.append(metadata.get("retainBackup", True))
    if len(matches) != 1:
        raise WorkspaceLifecycleError(
            "workspace_refresh_recovery_unproven",
            "Refresh staging has no unique matching update command",
        )
    return matches[0]


def _remove_runtime_entry(
    project: Path, workspace_id: str, expected: object, *, blocking: bool
) -> None:
    with manifest_lock(project, blocking=blocking):
        manifest = load_manifest(str(project), blocking=blocking)
        processes = manifest.raw.get("runtime_processes", {})
        current = processes.get(workspace_id) if isinstance(processes, dict) else None
        if current != expected:
            raise ProjectApplicationError(
                "runtime_process_changed", "Runtime process changed during reconcile"
            )

        def mutate(document: dict) -> None:
            values = document.get("runtime_processes", {})
            current_value = values.get(workspace_id) if isinstance(values, dict) else None
            if current_value != expected:
                raise ProjectApplicationError(
                    "runtime_process_changed", "Runtime process changed during reconcile"
                )
            del values[workspace_id]

        if not update_manifest_locked(project, mutate):
            raise ProjectApplicationError(
                "project_reconcile_failed", "Failed to remove stale runtime process"
            )


def select_qor_baseline(project_dir: str | Path, workspace_id: str, reason: str) -> None:
    from chipcompiler.project.api import project_manifest_mutator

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
    for value in values:
        key, separator, raw = value.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ProjectApplicationError("invalid_project_patch", f"Invalid --set: {value}")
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
        from chipcompiler.cli.project.config_fields import validate_project_field_value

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
