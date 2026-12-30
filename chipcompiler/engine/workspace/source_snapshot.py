"""Lock an idle fork source or pin a completed prefix of a live downstream run."""

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import chipcompiler.utility.workspace_lock as locks
from chipcompiler.data.flow.document import FlowDocument, FlowStepEntry, load_flow_document
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.step.projection import validate_generation_pointer
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.provenance import (
    UPSTREAM_PROVENANCE_FILENAME,
    read_upstream_provenance,
)
from chipcompiler.data.workspace.staging import refresh_staging_siblings
from chipcompiler.data.workspace.transaction import _lock_path, read_workspace_file_transaction
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.engine.snapshot.store import SNAPSHOT_FILENAME
from chipcompiler.engine.workspace.derive_plan import DerivePlan, plan_derive
from chipcompiler.project.records.manifest import MANIFEST_FILENAME, load_manifest
from chipcompiler.project.runtime_processes import (
    RuntimeProcessError,
    identity_is_live,
    validate_runtime_entry,
)
from chipcompiler.storage.generation.store import pin_step_generation
from chipcompiler.storage.generation.verify import GenerationHead, read_generation_head
from chipcompiler.storage.ledger.locking import _path_ledger_lock
from chipcompiler.storage.ledger.writer import write_recovered_ledger


@dataclass(frozen=True)
class ForkSourceContext:
    snapshot_flow_doc: FlowDocument
    prior_provenance: dict[str, Any] | None
    plan: DerivePlan
    source_stack: ExitStack
    fence: Callable[[], FlowDocument] | None = None

    @property
    def records(self) -> list[FlowStepEntry]:
        return self.snapshot_flow_doc.get("steps", [])

    @property
    def snapshot_mode(self) -> bool:
        return self.fence is not None

    def finish_source_read(self) -> None:
        """Run all source exit checks before publication, with the target still locked."""
        self.verify_unchanged()
        self.source_stack.close()

    def verify_unchanged(self, staging: Path | None = None) -> None:
        if self.fence is None:
            return
        self.fence()
        if staging is not None:
            path = staging / "home/flow.json"
            if not write_recovered_ledger(path, dict(self.snapshot_flow_doc)):
                raise OSError(f"Cannot persist fork snapshot: {path}")
            if load_flow_document(path) != self.snapshot_flow_doc:
                raise BlockingIOError("Staged step projections diverged from the fork snapshot")


def _validate_fork_metadata(source: Path) -> None:
    home = source / "home"
    for path in (
        home,
        source / "log",
        home / "flow.json",
        home / SNAPSHOT_FILENAME,
        home / UPSTREAM_PROVENANCE_FILENAME,
    ):
        if path.is_symlink():
            raise WorkspaceLifecycleError("workspace_invalid", f"Linked workspace metadata: {path}")
    if not (home / SNAPSHOT_FILENAME).is_file():
        raise WorkspaceLifecycleError(
            "workspace_invalid", f"Workspace has no Engineering Snapshot: {source}"
        )


def _validate_fork_steps(source: Path, records: list[FlowStepEntry]) -> None:
    """Check ownership before copytree follows links or reset removes any step's outputs."""
    names: set[str] = set()
    reserved = {"home", "origin", "config", "log", "defview", ".agent"}
    directories: set[str] = set()
    for record in records:
        name = record["name"]
        directory = recorded_step_directory(record)
        if (
            name in names
            or directory in directories
            or directory.lower() in reserved
            or (source / directory).is_symlink()
        ):
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Ambiguous or unsafe flow step: {name} ({directory})"
            )
        names.add(name)
        directories.add(directory)


def _read_source(source: Path, spec: dict[str, Any], source_stack: ExitStack) -> ForkSourceContext:
    _validate_fork_metadata(source)
    doc = load_flow_document(source / "home/flow.json")
    records = doc.get("steps", [])
    if not records:
        raise WorkspaceLifecycleError("workspace_invalid", f"Workspace has no flow steps: {source}")
    _validate_fork_steps(source, records)
    prior = read_upstream_provenance(source)
    plan = plan_derive(
        source,
        records,
        reset_from_step=spec["resetFromStep"],
        through_step=spec.get("throughStep", ""),
        bounded=spec.get("bounded"),
        prior_provenance=prior,
    )
    return ForkSourceContext(doc, prior, plan, source_stack)


def _check_runtime(source: Path, run_id: str | None, *, blocking: bool) -> None:
    if not (source.parent / MANIFEST_FILENAME).exists():
        return
    manifest = load_manifest(str(source.parent), blocking=blocking)
    registration = next(
        (w for w in manifest.workspaces if Path(w.workspace_path).resolve() == source), None
    )
    if registration is None or "runtime_processes" not in manifest.raw:
        return
    registry = manifest.raw["runtime_processes"]
    process = validate_runtime_entry(
        registry.get(registration.workspace_id) if isinstance(registry, dict) else None
    )
    if (
        not identity_is_live(process)
        or process["workspace_path"] != source.name
        or (run_id and process["run_id"] != run_id)
    ):
        raise BlockingIOError("No matching live source run")


def _cutpoint(context: ForkSourceContext) -> int:
    plan, records = context.plan, context.records
    if plan.mode == "full_reset" or not plan.reset_steps:
        raise BlockingIOError("No completed prefix")
    start = [row["name"] for row in records].index(plan.reset_steps[0])
    if (
        not start
        or any(row["state"] not in ("Success", "Skipped") for row in records[:start])
        or records[start]["state"] == "Ongoing"
        or not any(row["state"] == "Ongoing" for row in records[start + 1 :])
    ):
        raise BlockingIOError("Source is not running strictly downstream of the fork")
    return start


def _pin_prefix(stack: ExitStack, source: Path, context: ForkSourceContext, *, blocking: bool):
    pinned: dict[Path, GenerationHead] = {}
    for row in context.records:
        if row["state"] != "Success" or row["directory"] not in context.plan.hardlink_dirs:
            continue
        directory = source / row["directory"]
        generation, digest = validate_generation_pointer(row, step_name=row["name"])
        if generation is None and not (directory / ".generations").exists():
            continue
        snapshot = stack.enter_context(
            pin_step_generation(
                directory, row["name"], reader_instance_id=f"fork:{os.getpid()}", blocking=blocking
            )
        )
        head = snapshot.head
        if head is None or (head.active_generation_id, head.manifest_sha256) != (
            generation,
            digest,
        ):
            raise BlockingIOError(f"Source generation changed: {directory}")
        pinned[directory] = head
    return pinned


def _snapshot(
    source_stack: ExitStack,
    target_stack: ExitStack,
    source: Path,
    target: Path,
    spec: dict[str, Any],
    *,
    blocking: bool,
) -> ForkSourceContext:
    initial = source.lstat()
    if (
        not spec["resetFromStep"]
        or not stat.S_ISDIR(initial.st_mode)
        or refresh_staging_siblings(source)
        or any(p.name.startswith(f".ecc-delete-{source.name}-") for p in source.parent.iterdir())
    ):
        raise BlockingIOError(f"Workspace is busy: {source}")
    config_lock = _lock_path(source)
    had_config_lock = config_lock.exists()
    source_stack.enter_context(read_workspace_file_transaction(source))
    path = source / "home/flow.json"
    _validate_fork_metadata(source)
    with _path_ledger_lock(path, blocking=blocking):
        captured = _read_source(source, spec, source_stack)
        start = _cutpoint(captured)
    layout = [(r["name"], r["directory"]) for r in captured.records]
    _check_runtime(source, captured.snapshot_flow_doc.get("run_id"), blocking=blocking)
    pinned = _pin_prefix(source_stack, source, captured, blocking=blocking)

    def checked_document() -> FlowDocument:
        try:
            # A first config writer can create its lock during a lockless read.
            # Reject that change before publication, not only on transaction exit.
            if not had_config_lock and config_lock.exists():
                raise BlockingIOError("Source configuration changed")
            if not os.path.samestat(initial, source.lstat()):
                raise BlockingIOError("Source directory was replaced")
            _validate_fork_metadata(source)
            with _path_ledger_lock(path, blocking=blocking):
                current = load_flow_document(path)
                rows = current.get("steps", [])
                _validate_fork_steps(source, rows)
                if (
                    rows[:start] != captured.records[:start]
                    or [(r["name"], r["directory"]) for r in rows] != layout
                    or rows[start]["state"] == "Ongoing"
                    or read_upstream_provenance(source) != captured.prior_provenance
                ):
                    raise BlockingIOError("Fork prefix changed")
                for directory, head in pinned.items():
                    if read_generation_head(directory, expected_step_id=head.step_id) != head:
                        raise BlockingIOError(f"Source generation changed: {directory}")
                return current
        except (OSError, ValueError, WorkspaceError, WorkspaceLifecycleError) as exc:
            raise BlockingIOError(f"Cannot verify fork snapshot: {source}") from exc

    def checked_context() -> ForkSourceContext:
        current = replace(captured, snapshot_flow_doc=checked_document(), fence=checked_document)
        _cutpoint(current)
        _check_runtime(source, current.snapshot_flow_doc.get("run_id"), blocking=blocking)
        return current

    # A busy source must not leave a new target lock behind on a no-wait fork.
    current = checked_context()
    target_stack.enter_context(locks.workspace_lock(target, blocking=blocking))
    return checked_context() if blocking else current


def _try_source(
    source_stack: ExitStack,
    target_stack: ExitStack,
    source: Path,
    target: Path,
    spec: dict[str, Any],
    *,
    blocking: bool,
) -> ForkSourceContext | None:
    try:
        source_stack.enter_context(locks.workspace_lock(source, blocking=False))
    except BlockingIOError:
        try:
            return _snapshot(source_stack, target_stack, source, target, spec, blocking=blocking)
        except (
            OSError,
            ValueError,
            WorkspaceLifecycleError,
            WorkspaceError,
            RuntimeProcessError,
        ) as exc:
            raise BlockingIOError(f"Workspace is busy: {source}") from exc
    target_stack.enter_context(locks.workspace_lock(target, blocking=False))
    return None


@contextmanager
def acquire_fork_source(
    source: Path, target: Path, *, command_spec: dict[str, Any], blocking: bool
) -> Iterator[ForkSourceContext | None]:
    """Never wait for a second workspace lock while holding an unordered first one."""
    with ExitStack() as target_stack, ExitStack() as source_stack:
        try:
            context = _try_source(
                source_stack, target_stack, source, target, command_spec, blocking=blocking
            )
        except BlockingIOError:
            if not blocking:
                raise
            source_stack.close()
            target_stack.close()
            for directory in sorted((source, target), key=str):
                stack = source_stack if directory == source else target_stack
                stack.enter_context(locks.workspace_lock(directory))
            context = None
        if target.exists():
            source_stack.close()
            context = None
        elif context is None:
            context = _read_source(source, command_spec, source_stack)
        yield context
