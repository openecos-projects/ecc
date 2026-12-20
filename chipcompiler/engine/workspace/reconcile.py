"""Reconcile workspace publication, refresh exchanges and interrupted runs."""

import json
import os
import shutil
from pathlib import Path

from chipcompiler.project.manifest_write import update_manifest_locked
from chipcompiler.project.records.locking import manifest_lock
from chipcompiler.project.records.manifest import load_manifest
from chipcompiler.project.registration.errors import ProjectApplicationError
from chipcompiler.project.retention import is_intentionally_unregistered


def reconcile_orphan_workspace(project: Path, candidate: Path, *, blocking: bool) -> str | None:
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.lifecycle import (
        WorkspaceLifecycleError,
        workspace_command_fingerprint,
    )
    from chipcompiler.project.registration.manifest import project_manifest_mutator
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


def reconcile_workspace_state(
    project: Path,
    workspace_id: str,
    workspace: Path,
    *,
    blocking: bool,
    repairs: list[str],
) -> None:
    from chipcompiler.data.workspace.transaction import recover_workspace_file_transaction
    from chipcompiler.project.runtime_processes import (
        RuntimeProcessError,
        identity_is_live,
        validate_runtime_entry,
        write_run_result,
    )
    from chipcompiler.storage.ledger.recovery import recover_interrupted_run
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
    from chipcompiler.data.workspace.staging import refresh_staging_siblings
    from chipcompiler.engine.snapshot.store import (
        SNAPSHOT_FILENAME,
        read_engineering_snapshot_file,
        read_engineering_snapshot_from_directory,
    )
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


def recover_missing_workspace_refresh_exchange(
    project: Path, workspace_id: str, workspace: Path, *, blocking: bool
) -> bool:
    """Roll forward the portable exchange state after its first rename."""
    from chipcompiler.data.workspace.staging import refresh_staging_siblings
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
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
    from chipcompiler.project.registration.manifest import (
        project_manifest_mutator,
        workspace_backup_registration,
    )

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
