"""The one writer for the flow ledger (``home/flow.json``).

Normal workspace saves use :func:`save_ledger`: it stamps the
schema version, serializes under a per-path re-entrant lock, and reports
failure instead of raising, so callers can restore their in-memory state. For
a workspace ledger it also resets steps built from upstream runs that changed,
writes each step's results into its step directory and stamps the digest of
those results (see ``chipcompiler.storage.ledger.results``).
Recovery paths that deliberately do not load a Workspace use
:func:`write_recovered_ledger` under the caller's workspace lock.
"""

import logging
import os
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, cast

from chipcompiler.data.flow.build import FLOW_JSON_SCHEMA_VERSION
from chipcompiler.data.flow.document import (
    FLOW_TOPOLOGY_FIELD,
    STEP_RESULTS_DIGEST_FIELD,
    FlowStepEntry,
    ledger_workspace_directory,
)
from chipcompiler.data.flow.topology import stamp_flow_topology
from chipcompiler.data.schema_versions import SCHEMA_VERSION_FIELD
from chipcompiler.data.types import StateEnum
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.ledger.locking import (
    _FLOW_LOCK_NAME,
    _LOCKS,
    _LOCKS_GUARD,
    _lock_for,
    _path_ledger_lock,
    _reset_ledger_locks_after_fork,
    snapshot_existing_flow_ledger,
)

if TYPE_CHECKING:
    from chipcompiler.data.step.failure_types import StepFailure
    from chipcompiler.data.step.notice_types import StepNotice

logger = logging.getLogger(__name__)

_VALID_TRANSITIONS: dict[str, set[str]] = {
    StateEnum.Unstart.value: {
        StateEnum.Ongoing.value,
        StateEnum.Imcomplete.value,
        StateEnum.Skipped.value,
    },
    StateEnum.Pending.value: {
        StateEnum.Ongoing.value,
        StateEnum.Imcomplete.value,
        StateEnum.Skipped.value,
    },
    StateEnum.Ongoing.value: {
        StateEnum.Success.value,
        StateEnum.Imcomplete.value,
        StateEnum.Invalid.value,
        StateEnum.Skipped.value,
    },
    # Terminal states have no normal outgoing lifecycle transitions. An
    # Incomplete optional step may still be deliberately skipped. Batch resets
    # (clear_flow_states, suffix invalidation) assign Unstart directly and
    # bypass this guard by design.
    StateEnum.Success.value: set(),
    # A failed optional step may still be deliberately skipped by the user.
    StateEnum.Imcomplete.value: {StateEnum.Skipped.value},
    StateEnum.Invalid.value: set(),
    StateEnum.Skipped.value: set(),
}

_ = (_FLOW_LOCK_NAME, _LOCKS, _LOCKS_GUARD, _lock_for, _reset_ledger_locks_after_fork)


@contextmanager
def ledger_lock(flow):
    """Hold the shared cross-process & per-path lock across a read-modify-write transaction."""
    path = flow.path
    if path is None:
        yield
        return
    with _path_ledger_lock(path):
        yield


def write_recovered_ledger(path: Path, document: dict) -> bool:
    """Publish an existing raw ledger without restamping or projecting step state.

    Reconciliation and interrupted-run recovery operate before workspace hydration.
    """
    from chipcompiler.utility import json_write

    return json_write(path, document)


def save_ledger(flow) -> bool:
    """Persist *flow* to disk with the current schema version.

    The in-process lock is shared by every writer of the same path, so two
    flows over one workspace serialize their writes the way one EngineFlow's
    instance lock used to. Each step's ``state.json`` is written before
    ``flow.json``; a failure restores both the files and memory.
    """
    if getattr(flow, "read_only", False):
        raise RuntimeError("flow ledger is read-only")

    from chipcompiler.storage.generation.verify import generation_store_lock
    from chipcompiler.storage.ledger.results import (
        HeadSnapshot,
        existing_step_generation_roots,
        persist_step_results,
        restore_step_results,
        results_digest,
        synchronize_step_generation_pointers,
        verify_observed_heads,
    )
    from chipcompiler.utility import json_write
    from chipcompiler.utility.file import PostReplaceFsyncError, write_bytes_atomic
    from chipcompiler.utility.json import consume_last_json_write_post_replace_error

    path = flow.path
    if path is None:
        return False
    flow_path = Path(path)
    with _path_ledger_lock(path):
        managed_fields = (SCHEMA_VERSION_FIELD, STEP_RESULTS_DIGEST_FIELD, FLOW_TOPOLOGY_FIELD)
        previous_document = {
            field: deepcopy(flow.data[field]) for field in managed_fields if field in flow.data
        }
        steps = flow.data.get("steps", [])
        had_steps = "steps" in flow.data
        previous_steps = deepcopy(steps)
        snapshot = snapshot_existing_flow_ledger(flow_path)
        if snapshot is None:
            return False
        flow_existed = snapshot.existed
        previous_flow_bytes = snapshot.raw_bytes
        previous_disk_doc = snapshot.parsed_doc
        # A malformed ledger may hold non-object steps; they carry no results.
        records = cast("list[FlowStepEntry]", [step for step in steps if isinstance(step, dict)])
        workspace_directory = ledger_workspace_directory(path)
        written: list = []

        def _restore_memory() -> None:
            if previous_disk_doc is not None:
                # R16-04: Synchronize in-memory flow.data with the authoritative on-disk ledger
                # even when callers mutated flow.data directly before invoking save_ledger().
                flow.data.clear()
                flow.data.update(deepcopy(previous_disk_doc))
                return
            for field in managed_fields:
                if field in previous_document:
                    flow.data[field] = previous_document[field]
                else:
                    flow.data.pop(field, None)
            if had_steps:
                if isinstance(steps, list) and isinstance(previous_steps, list):
                    steps[:] = previous_steps
                    flow.data["steps"] = steps
                else:
                    flow.data["steps"] = previous_steps
            else:
                flow.data.pop("steps", None)

        def _rollback() -> None:
            restore_errors = restore_step_results(written)
            _restore_memory()
            if restore_errors:
                failed_paths = ", ".join(str(p) for p, _ in restore_errors)
                raise WorkspaceError(
                    "workspace.revision_conflict",
                    (
                        "Failed to restore per-step state files during ledger rollback "
                        f"({failed_paths}); uncommitted projections were purged where possible."
                    ),
                    category="concurrency",
                ) from restore_errors[0][1]

        # R12-05 / R14-F06 / R14-F07: Hold ALL canonical sorted step locks across the ENTIRE
        # transaction INCLUDING rollback so failed writes never restore state.json unlocked!
        with ExitStack() as gen_locks:
            try:
                observed_heads: dict[str, HeadSnapshot | None] | None = None
                if workspace_directory is not None:
                    for gen_root in existing_step_generation_roots(workspace_directory, records):
                        gen_locks.enter_context(generation_store_lock(gen_root, create=False))
                    _reset_stale_steps(workspace_directory, records)
                    observed_heads = synchronize_step_generation_pointers(
                        workspace_directory, records
                    )
                flow.data[SCHEMA_VERSION_FIELD] = FLOW_JSON_SCHEMA_VERSION
                stamp_flow_topology(flow.data)
                if workspace_directory is not None:
                    written = persist_step_results(
                        workspace_directory, records, expected_heads=observed_heads
                    )
                    assert observed_heads is not None
                    verify_observed_heads(workspace_directory, records, observed_heads)
                    flow.data[STEP_RESULTS_DIGEST_FIELD] = results_digest(records)
                consume_last_json_write_post_replace_error()
                if json_write(path, deepcopy(flow.data)):
                    return True
            except OSError:
                logger.exception("Failed to write the step results of %s", path)
                _rollback()
                return False
            except Exception:
                _rollback()
                raise

            # R15-06: Distinguish post-replace directory fsync failure (uncertain commit) from
            # pre-replace failure so raw flow.json and step state.json are reconciled together.
            post_replace_err = consume_last_json_write_post_replace_error()
            if post_replace_err is not None:
                flow_restore_err: OSError | None = None
                flow_restored = False
                try:
                    if flow_existed:
                        if previous_flow_bytes is not None:
                            write_bytes_atomic(flow_path, previous_flow_bytes)
                            flow_restored = True
                    else:
                        flow_path.unlink(missing_ok=True)
                        flow_restored = True
                except PostReplaceFsyncError as exc:
                    flow_restored = True
                    flow_restore_err = exc
                except OSError as exc:
                    flow_restore_err = exc
                state_restore_errors = restore_step_results(written)
                _restore_memory()
                raise WorkspaceError(
                    "workspace.revision_conflict",
                    (
                        f"Ledger directory fsync failed after replacing {flow_path} "
                        f"({post_replace_err}); reconciled persisted projections, commit "
                        "durability is uncertain."
                    ),
                    category="concurrency",
                    details={
                        "commit_uncertain": True,
                        "stage": "flow_ledger_fsync",
                        "flow_restored": flow_restored,
                        "flow_restore_fsync_failed": flow_restore_err is not None,
                        "state_restore_failed": bool(state_restore_errors),
                    },
                ) from post_replace_err

            # Keep memory and disk describing the same document while still holding all locks.
            _rollback()
            return False


def reset_step_record(record: FlowStepEntry) -> None:
    """Mark one ledger step Unstart, clearing the results of its last run."""
    from chipcompiler.data.step.projection import replace_step_results

    replace_step_results(
        cast("dict[str, object]", record),
        {"state": StateEnum.Unstart.value, "runtime": "", "peak memory (mb)": 0},
    )


def _reset_stale_steps(
    workspace_directory, records: list[FlowStepEntry]
) -> list[tuple[FlowStepEntry, FlowStepEntry]]:
    """Reset Success steps built from upstream runs that changed since.

    Returns each reset record with its previous content.
    """
    from chipcompiler.data.step import recorded_step_directory
    from chipcompiler.storage.artifacts.stale import stale_steps

    directories: dict[str, FlowStepEntry] = {}
    for record in records:
        try:
            directories[recorded_step_directory(record)] = record
        except ValueError:
            continue
    reset = []
    for stale in stale_steps(workspace_directory, list(directories)):
        record = directories[stale.step_directory]
        if record.get("state") == StateEnum.Success.value:
            reset.append((record, deepcopy(record)))
            reset_step_record(record)
            logger.info(
                "[FLOW] %s is stale: built from changed upstream runs in %s",
                record.get("name"),
                ", ".join(
                    [changed.step_directory for changed in stale.changed_inputs]
                    + list(stale.stale_upstream)
                ),
            )
    return reset


def validate_transition(old_state: str | None, new_state: str, step_name: str, tool: str) -> None:
    """Raise ``ValueError`` on illegal lifecycle transitions.

    Used by :func:`set_flow_state` and explicit deliberate-skip transitions;
    batch resets bypass it by design.
    """
    if old_state is None or old_state == new_state:
        return
    allowed = _VALID_TRANSITIONS.get(old_state, set())
    if new_state not in allowed:
        raise ValueError(
            f"Illegal state transition for {step_name}/{tool}: "
            f"{old_state} -> {new_state}. "
            f"Allowed transitions from {old_state}: {sorted(allowed) or 'none'}"
        )


def set_flow_state(
    flow,
    name: str,
    tool: str,
    state: str | StateEnum,
    runtime: str | None = None,
    peak_memory: float | None = None,
    *,
    clear_runtime_operation: bool = False,
    failure: "StepFailure | None" = None,
    notices: "list[StepNotice] | None" = None,
    persist=None,
) -> bool:
    """Move one ledger step to *state*, rolling memory back if the save fails.

    The step keeps *failure* as the record of why it did not finish and
    *notices* as the decisions its tool made on its own; earlier ones are
    dropped, so only the last attempt's remain.
    ``persist`` overrides the writer (the engine passes its own ``save`` so
    callers can substitute persistence); it defaults to :func:`save_ledger`.
    """
    write = persist if persist is not None else (lambda: save_ledger(flow))
    state_value = str(state)
    with ledger_lock(flow):
        steps = flow.data.get("steps", [])
        for index, step in enumerate(steps):
            if step.get("name") != name or step.get("tool") != tool:
                continue
            old_state = step.get("state")
            validate_transition(old_state, state_value, name, tool)
            previous_step = deepcopy(step)
            had_root_run_id = "run_id" in flow.data
            previous_root_run_id = flow.data.get("run_id")
            step["state"] = state_value
            if state_value in {StateEnum.Ongoing.value, StateEnum.Unstart.value}:
                step.pop("resource_observation", None)
                step.pop("checklist_waiver", None)
            if runtime is not None:
                step["runtime"] = runtime
            if peak_memory is not None:
                step["peak memory (mb)"] = peak_memory
            if failure is not None:
                step["failure"] = failure
            else:
                step.pop("failure", None)
            if notices:
                step["notices"] = notices
            else:
                step.pop("notices", None)
            info = step.get("info", {})
            exec_marker = info.get("execution") if isinstance(info, dict) else None
            durable_run_id = (
                exec_marker.get("run_id")
                if isinstance(exec_marker, dict) and isinstance(exec_marker.get("run_id"), str)
                else os.environ.get("ECOS_RUN_ID")
            )
            if (
                isinstance(durable_run_id, str)
                and 0 < len(durable_run_id) <= 256
                and durable_run_id == durable_run_id.strip()
            ):
                flow.data["run_id"] = durable_run_id
            if clear_runtime_operation and isinstance(info, dict):
                info.pop("runtime_operation", None)
                info.pop("execution", None)

            if flow.path is None:
                return True
            try:
                saved = bool(write())
            except Exception:
                flow.data["steps"][index] = previous_step
                if had_root_run_id:
                    flow.data["run_id"] = previous_root_run_id
                else:
                    flow.data.pop("run_id", None)
                raise
            if not saved:
                flow.data["steps"][index] = previous_step
                if had_root_run_id:
                    flow.data["run_id"] = previous_root_run_id
                else:
                    flow.data.pop("run_id", None)
                logger.error(
                    "Failed to persist flow state for %s/%s (state=%s)",
                    name,
                    tool,
                    state_value,
                )
                return False
            return True
    return False


def clear_flow_states(flow, *, persist=None) -> bool:
    """Reset every step to Unstart and persist once."""
    write = persist if persist is not None else (lambda: save_ledger(flow))
    with ledger_lock(flow):
        previous_data = deepcopy(flow.data)
        try:
            for step in flow.data.get("steps", []):
                reset_step_record(step)
            if write():
                return True
        except Exception:
            flow.data = previous_data
            raise
        flow.data = previous_data
        return False


def invalidate_step_and_suffix(
    flow,
    step_name: str,
    tool: str,
    *,
    log=None,
    on_locked_commit=None,
) -> bool:
    """Mark *step_name*/*tool* and every later step unstarted in the authoritative ledger (P1-N09).

    Returns False if the target step is missing (never silently succeeds on unknown steps!)
    and executes optional *on_locked_commit* (e.g., subflow.json persistence) atomically
    inside the same `ledger_lock(flow)` critical section.
    """
    steps = flow.data.get("steps", [])
    start = next(
        (
            index
            for index, step in enumerate(steps)
            if isinstance(step, dict) and step.get("name") == step_name and step.get("tool") == tool
        ),
        None,
    )
    if start is None:
        if not steps and getattr(flow, "path", None) is None:
            if on_locked_commit is not None:
                return on_locked_commit() is not False
            return True
        if log is not None:
            log.error(
                "Cannot invalidate unknown step '%s' (tool='%s') in flow ledger", step_name, tool
            )
        return False
    with ledger_lock(flow):
        previous_data = deepcopy(flow.data)
        try:
            for step in steps[start:]:
                if not isinstance(step, dict):
                    continue
                step["state"] = StateEnum.Unstart.value
                step["runtime"] = ""
                step["peak memory (mb)"] = 0
                step.pop("active_generation_id", None)
                step.pop("manifest_sha256", None)
            saved = save_ledger(flow)
        except Exception:
            flow.data = previous_data
            raise
        if not saved:
            flow.data = previous_data
            if log is not None:
                log.error("Failed to persist the flow reset for %s", step_name)
            return False
        committed_reset_data = deepcopy(flow.data)
        if on_locked_commit is not None:
            commit_exc: Exception | None = None
            commit_ok: object = True
            try:
                commit_ok = on_locked_commit()
            except Exception as exc:
                commit_exc = exc
            if commit_exc is not None or commit_ok is False:
                flow.data = previous_data
                rollback_exc: Exception | None = None
                try:
                    rolled_back = bool(save_ledger(flow))
                except Exception as r_exc:
                    rolled_back = False
                    rollback_exc = r_exc
                if not rolled_back:
                    # R12-04: Compensating ledger rollback failed while Unstart remains persisted
                    # on disk. Synchronize memory to disk truth and fail loudly.
                    flow.data = committed_reset_data
                    if log is not None:
                        log.error(
                            "Failed to roll back ledger after subflow commit failure for %s; "
                            "ledger remains Unstart on disk",
                            step_name,
                        )
                    raise WorkspaceError(
                        "workspace.revision_conflict",
                        (
                            f"Subflow commit failed for '{step_name}' and compensating ledger "
                            "rollback failed; ledger remains Unstart on disk."
                        ),
                        category="concurrency",
                    ) from (rollback_exc or commit_exc)
                if log is not None:
                    log.error(
                        "Subflow commit failed for %s; rolled back ledger",
                        step_name,
                    )
                return False
        return True


def invalidate_for_subflow(
    workspace, step_name: str, tool: str, *, save_stages: Callable[[], bool]
) -> bool:
    """Reset the suffix and publish the derived stages under the same ledger lock."""
    flow = workspace.flow
    with ledger_lock(flow):
        creating = flow.path is not None and not flow.path.exists()

        def persist_stages() -> bool:
            saved = save_stages()
            if not saved and creating:
                # The initial reset has no previous ledger to restore.
                workspace.logger.error(
                    "Could not initialize %s stages, retaining the new ledger reset", step_name
                )
                return True
            return saved

        return invalidate_step_and_suffix(
            flow,
            step_name,
            tool,
            log=getattr(workspace, "logger", None),
            on_locked_commit=persist_stages,
        )


def commit_step_generation_pointer(
    flow,
    step_name: str,
    generation_id: str,
    manifest_sha256: str,
) -> bool:
    """Record the authoritative D2 immutable generation pointer on the step's ledger entry.

    Validates ``(generation_id, manifest_sha256)`` as an indivisible pair against the current
    on-disk Generation Head under coordinated ledger + generation-store locking (F04 / F05).
    """
    if (
        not isinstance(generation_id, str)
        or not generation_id
        or not isinstance(manifest_sha256, str)
        or not manifest_sha256
    ):
        return False
    from chipcompiler.data.step.directories import recorded_step_directory
    from chipcompiler.storage.generation.verify import (
        HEAD_NAME,
        generation_store_lock,
        read_generation_head,
        validate_single_component,
        verify_generation_head_and_manifest,
    )
    from chipcompiler.storage.ledger.results import existing_step_generation_roots

    try:
        safe_gen_id = validate_single_component(
            generation_id,
            label="generation_id",
            forbid_dot_prefix=True,
            forbidden_names=(HEAD_NAME,),
            max_length=128,
            category="concurrency",
        )
    except WorkspaceError:
        return False

    with ledger_lock(flow):
        steps = flow.data.get("steps", [])
        records = cast("list[FlowStepEntry]", [step for step in steps if isinstance(step, dict)])
        target = next(
            (step for step in records if step.get("name") == step_name),
            None,
        )
        if target is None:
            return False
        workspace_directory = (
            ledger_workspace_directory(flow.path) if flow.path is not None else None
        )
        step_dir = None
        if workspace_directory is not None:
            try:
                step_dir = workspace_directory / recorded_step_directory(target)
            except ValueError:
                step_dir = None

        previous_data = deepcopy(flow.data)
        # R13-07 / R15-04: Acquire ALL step generation locks in canonical sorted order across
        # commit AND best-effort marker cleanup, but separate durable commit rollback from
        # post-commit maintenance so cleanup I/O failures NEVER revert committed memory!
        with ExitStack() as gen_locks:
            try:
                if workspace_directory is not None:
                    for gen_root in existing_step_generation_roots(workspace_directory, records):
                        gen_locks.enter_context(generation_store_lock(gen_root, create=False))
                    # R10-05: Require an authoritative on-disk Head + verified manifest for any
                    # persisted workspace step; never accept fabricated pointers without a store.
                    if step_dir is None or not step_dir.is_dir():
                        return False
                    head = read_generation_head(step_dir, expected_step_id=step_name)
                    if head is None:
                        return False
                    verify_generation_head_and_manifest(
                        step_dir,
                        head,
                        expected_step_id=step_name,
                    )
                    if (
                        head.active_generation_id != safe_gen_id
                        or head.manifest_sha256 != manifest_sha256
                    ):
                        return False
                target_map = cast("dict[str, object]", target)
                target_map["active_generation_id"] = safe_gen_id
                target_map["manifest_sha256"] = manifest_sha256
                if not save_ledger(flow):
                    flow.data = previous_data
                    return False
            except Exception:
                flow.data = previous_data
                raise

            # R14-F03 / R15-04: Durable commit succeeded; clear .uncertain markers strictly as
            # best-effort maintenance without touching committed flow.data on failure.
            if step_dir is not None:
                try:
                    _clear_step_uncertain_markers(step_dir / ".generations")
                except OSError as exc:
                    logger.warning(
                        "Best-effort uncertainty marker cleanup failed for %s: %s",
                        step_dir,
                        exc,
                    )
        return True


def _clear_step_uncertain_markers(generations_root) -> None:
    """Best-effort cleanup of ``.generations/.uncertain/*.json`` after commit (R14-F03/R15-04)."""
    from contextlib import suppress

    from chipcompiler.storage.generation.paths import open_dir_nofollow

    uncertain = generations_root / ".uncertain"
    if not uncertain.is_dir() or uncertain.is_symlink():
        return
    try:
        u_fd = open_dir_nofollow(generations_root, (".uncertain",), create=False)
    except (FileNotFoundError, WorkspaceError, OSError):
        return
    try:
        try:
            entries = os.listdir(u_fd)
        except OSError as exc:
            logger.warning("Unable to enumerate uncertainty markers under %s: %s", uncertain, exc)
            return
        for name in entries:
            if name.endswith(".json"):
                with suppress(OSError):
                    os.unlink(name, dir_fd=u_fd)
        with suppress(OSError):
            os.fsync(u_fd)
    finally:
        os.close(u_fd)
