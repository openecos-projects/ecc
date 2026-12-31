#!/usr/bin/env python
"""Derive a fresh-identity Workspace copy from an existing Workspace."""

import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any

from chipcompiler.data.flow.document import FlowStepEntry, load_flow_document
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.types import LEC_STEP_TOOLS
from chipcompiler.data.workspace.config_manifest import (
    refresh_relocated_derived_configs,
    unmodified_derived_configs,
)
from chipcompiler.data.workspace.provenance import bounded_origin
from chipcompiler.engine.snapshot.store import (
    SNAPSHOT_FILENAME,
    STALE_SNAPSHOT_FILENAME,
    create_engineering_snapshot,
)
from chipcompiler.engine.workspace.clone import (
    STEP_GENERATION_ENTRIES,
    copy_workspace_tree,
    remove_workspace_copy,
)
from chipcompiler.engine.workspace.derive_plan import DerivePlan, plan_derive
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    command_retry_matches,
    workspace_command_fingerprint,
    write_workspace_command,
)
from chipcompiler.engine.workspace.paths import (
    _rewrite_json_value,
    relocate_input,
    replace_path_prefix,
    rewrite_lec_config_paths,
    rewrite_workspace_json_paths,
    rewrite_workspace_tcl_paths,
)
from chipcompiler.engine.workspace.provenance import (
    UPSTREAM_PROVENANCE_FILENAME,
    build_upstream_provenance,
    entry_input_digests,
    read_upstream_provenance,
    write_upstream_provenance,
)
from chipcompiler.project.runtime_processes import is_run_history_file
from chipcompiler.storage.artifacts.retained import (
    validate_retained_lineage,
    validate_source_entry,
    verify_retained_outputs,
)
from chipcompiler.storage.generation.nfs import PINS_DIR_NAME
from chipcompiler.utility.path import path_is_within

_REPLAY_VIEW_FILENAME = "replay-view.json"
_RUNTIME_COMMANDS_FILENAME = "runtime-commands.json"
_WORKSPACE_COMMANDS_FILENAME = "workspace-commands.json"

WorkspacePublisher = Callable[[Callable[[], AbstractContextManager[Any]]], Any]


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


def _validate_fork_steps(source: Path, records: list[FlowStepEntry]) -> None:
    """Check ownership before copytree follows links or reset removes any step's outputs."""
    names: set[str] = set()
    reserved = {"home", "origin", "config", "log", "defview", ".agent"}
    directories: set[str] = set()
    for record in records:
        name = record["name"]
        directory = recorded_step_directory(record)
        path = source / directory
        if (
            name in names
            or directory in directories
            or directory.lower() in reserved
            or path.is_symlink()
        ):
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Ambiguous or unsafe flow step: {name} ({directory})"
            )
        names.add(name)
        directories.add(directory)


def publish_copied_workspace(
    source_directory: str | Path,
    target_directory: str | Path,
    *,
    command_spec: dict[str, Any],
    command_id: str = "",
    cause: str = "workspace.derived",
    blocking: bool = True,
    project_id: str = "",
    source_workspace_id: str = "",
    target_workspace_id: str = "",
    prepare_workspace: Callable[[Any, DerivePlan, dict[str, Any] | None], None],
    rewrite_target: Callable[[Path, Path, DerivePlan], None] | None = None,
    commit_workspace: WorkspacePublisher | None = None,
) -> Any:
    """Copy ``source_directory`` into a staged sibling, snapshot, and atomically publish.

    Excludes source-private ``.agent`` trees, per-run ``log/`` history, and
    transient command/snapshot markers. Callers supply domain-specific hooks
    for staging preparation, flow reset, and path rewriting. A caller that
    registers the copy can wrap publication and registration in its own lock.
    """
    from chipcompiler.storage.workspace import load_workspace
    from chipcompiler.utility.workspace_lock import workspace_lock

    source = Path(source_directory).expanduser().resolve()
    target = Path(target_directory).expanduser().resolve()
    if path_is_within(target, source):
        raise WorkspaceLifecycleError(
            "workspace_invalid", f"Target directory is inside the source Workspace: {target}"
        )

    fingerprint = workspace_command_fingerprint("derive", command_spec, None)
    # Blocking acquisition uses a stable path order so two derives can never
    # deadlock. A non-blocking acquisition never waits, so it cannot deadlock
    # either; it takes the source lock first so a busy source fails before the
    # target's sibling lock file is created (#400).
    locks = sorted((source, target), key=lambda path: str(path)) if blocking else (source, target)
    with workspace_lock(locks[0], blocking=blocking), workspace_lock(locks[1], blocking=blocking):
        _sweep_stale_staging(target)
        if target.exists():
            if command_id and command_retry_matches(target, command_id, fingerprint):
                workspace = load_workspace(target)
                if workspace is not None:
                    if commit_workspace is not None:
                        return commit_workspace(lambda: nullcontext(workspace))
                    return workspace
            raise WorkspaceLifecycleError("workspace_exists", f"Workspace already exists: {target}")
        _validate_fork_metadata(source)
        if not (source / "home" / SNAPSHOT_FILENAME).is_file():
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Workspace has no Engineering Snapshot: {source}"
            )
        records = load_flow_document(source / "home/flow.json").get("steps", [])
        if not records:
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Workspace has no flow steps: {source}"
            )
        _validate_fork_steps(source, records)
        prior_provenance = read_upstream_provenance(source)
        plan = plan_derive(
            source,
            records,
            reset_from_step=command_spec["resetFromStep"],
            through_step=command_spec.get("throughStep", ""),
            bounded=command_spec.get("bounded"),
            prior_provenance=prior_provenance,
        )
        outputs = validate_retained_lineage(source, records, plan, prior_provenance)
        if plan.mode != "full_reset" or records[0]["tool"] in LEC_STEP_TOOLS:
            from chipcompiler.tools.chain import iter_workspace_steps

            original = load_workspace(source, read_only=True)
            if original is None:
                raise WorkspaceLifecycleError(
                    "workspace_invalid", f"Cannot open Workspace: {source}"
                )
            validate_source_entry(original, plan, iter_workspace_steps(original))
        output_dirs = {link.step_directory for link in outputs.values()}
        staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.staging-", dir=target.parent))
        staging.rmdir()
        try:

            def ignore_source_history(path: str, names: list[str]) -> list[str]:
                directory = Path(path)
                if directory == source:
                    return [".agent", *plan.skip_dirs]
                if directory.parent == source and directory.name in output_dirs:
                    return ["output"]
                if directory.parent == source and directory.name in plan.reset_dirs:
                    return [
                        name
                        for name in names
                        if name in STEP_GENERATION_ENTRIES
                        or (
                            name in {"output", "data", "feature", "analysis", "report", "log"}
                            and (directory / name).is_dir()
                        )
                    ]
                # copytree dereferences links. A sealed file or source proof
                # must never become a seemingly valid regular copy that way.
                sealed = ".generations" in directory.relative_to(source).parts
                proof = directory == source / "home"
                history = directory == source / "log"
                if any(
                    (directory / name).is_symlink()
                    for name in names
                    if sealed
                    or name == ".generations"
                    or (proof and name == UPSTREAM_PROVENANCE_FILENAME)
                    or (history and name.endswith(".events.jsonl"))
                ):
                    raise WorkspaceLifecycleError(
                        "workspace_invalid", f"Linked generation or lineage in {directory}"
                    )
                if directory.parent.parent == source and directory.name == ".generations":
                    # Pins belong to readers of the source. They cannot be released in the copy.
                    return [PINS_DIR_NAME]
                if directory == source / "home":
                    return [name for name in names if name == _REPLAY_VIEW_FILENAME]
                if history:
                    return [name for name in names if is_run_history_file(name)]
                return []

            copy_workspace_tree(
                source,
                staging,
                hardlink_top_dirs=plan.hardlink_dirs,
                ignore=ignore_source_history,
            )
            verify_retained_outputs(source, outputs, staging=staging)
            home = staging / "home"
            for name in (
                STALE_SNAPSHOT_FILENAME,
                _RUNTIME_COMMANDS_FILENAME,
                _WORKSPACE_COMMANDS_FILENAME,
            ):
                (home / name).unlink(missing_ok=True)

            # Hydrate the source entry binding before discarding its provenance:
            # a step-local golden may refer to that same origin file.
            # The copied ledger still names generations omitted from this fork.
            workspace = load_workspace(staging, defer_flow_options=True)
            (home / UPSTREAM_PROVENANCE_FILENAME).unlink(missing_ok=True)
            if workspace is None:
                raise WorkspaceLifecycleError(
                    "workspace_invalid", f"Workspace cannot be opened: {source}"
                )
            from chipcompiler.utility.log import close_workspace_logger

            try:
                prepare_workspace(workspace, plan, prior_provenance)
            finally:
                close_workspace_logger(workspace.design.name, staging)

            snapshot = create_engineering_snapshot(
                workspace, workspace_id=target_workspace_id or None, cause=cause
            )
            if rewrite_target is not None:
                rewrite_target(staging, target, plan)
            if command_id:
                write_workspace_command(
                    staging,
                    command_id,
                    fingerprint,
                    snapshot["workspaceId"],
                    snapshot["workspaceRevision"],
                    metadata={
                        "operation": "derive",
                        "projectId": project_id,
                        "workspaceId": target_workspace_id,
                        "workspacePath": str(target),
                        "sourceWorkspaceId": source_workspace_id,
                        "request": command_spec,
                        "summary": plan.summary(),
                    },
                )

            @contextmanager
            def publish():
                staging.rename(target)
                try:
                    derived = load_workspace(target)
                    if derived is None:
                        raise WorkspaceLifecycleError(
                            "workspace_invalid", f"Derived Workspace cannot be opened: {target}"
                        )
                    yield derived
                except BaseException:
                    close_workspace_logger(workspace.design.name, target)
                    remove_workspace_copy(target)
                    raise

            if commit_workspace is not None:
                return commit_workspace(publish)
            with publish() as derived:
                return derived
        finally:
            remove_workspace_copy(staging)


def derive_workspace(
    source_directory: str | Path,
    target_directory: str | Path,
    *,
    reset_from_step: str = "",
    through_step: str = "",
    bounded: bool | None = None,
    command_id: str = "",
    cause: str = "workspace.derived",
    blocking: bool = True,
    project_id: str = "",
    source_workspace_id: str = "",
    target_workspace_id: str = "",
    step_subprocess: bool | None = None,
    commit_workspace: WorkspacePublisher | None = None,
) -> Any:
    """Copy ``source_directory`` to ``target_directory`` under a new identity.

    The source stays read-only and byte-identical. The target receives a new
    Engineering Snapshot (target_workspace_id or a fresh ID, revision 1, ``cause``), an empty
    runtime command ledger, and no inherited workspace command records. With an
    empty ``reset_from_step`` the whole flow is prepared for a rerun; otherwise
    only the named step and its flow suffix are reset while earlier steps keep
    their Success state and artifacts (hardlinked read-only where safe).

    When ``through_step`` ends before the terminal ``harden`` step (or
    ``bounded=True``), the ledger contains only the inclusive requested range
    with entry inputs frozen into ``origin/``; when continuing through
    ``harden`` without ``bounded=True``, upstream steps and original ``origin/``
    RTL provenance are preserved in full.

    Returns the loaded derived workspace.
    """
    source = Path(source_directory).expanduser().resolve()
    target = Path(target_directory).expanduser().resolve()
    if step_subprocess is not None and not isinstance(step_subprocess, bool):
        raise WorkspaceLifecycleError("invalid_value", "step_subprocess must be a boolean")
    command_spec = {
        "directory": str(source),
        "targetDirectory": str(target),
        "resetFromStep": reset_from_step,
        **({"throughStep": through_step} if through_step else {}),
        **({"bounded": bounded} if bounded is not None else {}),
        **({"stepSubprocess": step_subprocess} if step_subprocess is not None else {}),
    }

    def prepare_workspace(
        workspace: Any, plan: DerivePlan, prior_provenance: dict[str, Any] | None
    ) -> None:
        from chipcompiler.data.parameter import save_parameter
        from chipcompiler.data.workspace.inputs import bind_frozen_filelist

        previous = workspace.parameters.data.get("file_list")
        bind_frozen_filelist(workspace)
        if workspace.parameters.data.get("file_list") != previous and not save_parameter(
            workspace.parameters
        ):
            raise OSError("Cannot persist frozen RTL filelist")
        _prepare_derived_flow(
            workspace,
            plan,
            through_step,
            source=source,
            target=target,
            source_workspace_id=source_workspace_id or source.name,
            prior_provenance=prior_provenance,
        )
        if step_subprocess is not None:
            from chipcompiler.storage.ledger.options import save_step_subprocess

            save_step_subprocess(workspace.flow, value=step_subprocess)

    def rewrite_target(staging: Path, published: Path, plan: DerivePlan) -> None:
        def relocate(value: str) -> str:
            return replace_path_prefix(
                replace_path_prefix(value, str(source), str(published)),
                str(staging),
                str(published),
            )

        clean_configs = unmodified_derived_configs(staging)
        rewritten = rewrite_workspace_json_paths(
            staging, relocate, inherited_steps=plan.hardlink_dirs - {"origin"}
        )
        rewrite_lec_config_paths(staging, relocate)
        rewrite_workspace_tcl_paths(
            staging,
            lambda text: text.replace(f"{source}/", f"{published}/").replace(
                f"{staging}/", f"{published}/"
            ),
        )
        if not refresh_relocated_derived_configs(staging, clean_configs, rewritten):
            raise OSError(f"Failed to update derived Workspace configuration: {staging}")

    return publish_copied_workspace(
        source,
        target,
        command_spec=command_spec,
        command_id=command_id,
        cause=cause,
        blocking=blocking,
        project_id=project_id,
        source_workspace_id=source_workspace_id,
        target_workspace_id=target_workspace_id,
        prepare_workspace=prepare_workspace,
        rewrite_target=rewrite_target,
        commit_workspace=commit_workspace,
    )


def _derive_provenance(
    workspace,
    plan: DerivePlan,
    source: Path,
    source_workspace_id: str,
    prior: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Capture the physical handoff before resetting steps or pruning outputs."""
    from chipcompiler.data.signoff.evidence import _predecessor_design_step
    from chipcompiler.data.types import StepEnum

    records = workspace.flow.steps()
    names = [row["name"] for row in records]
    # The operation is reported by plan.summary(); provenance identifies the
    # producer of the design in origin, not necessarily the most recent fork.
    bounded_prior = bounded_origin(prior) if prior else None
    has_handoff = bool(bounded_prior and StepEnum.SYNTHESIS.value not in names)
    if plan.mode == "full_reset":
        return bounded_prior if has_handoff else None
    entry = plan.reset_steps[0]
    if entry == StepEnum.SYNTHESIS.value:
        return None

    provenance = build_upstream_provenance(
        workspace,
        mode=plan.mode,
        source_workspace_id=source_workspace_id,
        source_workspace_path=source,
        branch_step=entry,
        entry_step=entry,
        end_step=plan.reset_steps[-1],
        inherited_step_names=(
            plan.preserved_steps if plan.mode == "continuation" else names[: names.index(entry)]
        ),
        prior_provenance=prior,
        attempt_workspace_dir=source,
    )
    if bounded_prior and has_handoff:
        if plan.mode == "continuation":
            # The frozen design and this ledger's inherited prefix have distinct producers.
            provenance["bounded_origin"] = bounded_prior
            return provenance
        inherited_steps = {
            **bounded_prior.get("inherited_steps", {}),
            **provenance["inherited_steps"],
        }
        if _predecessor_design_step(records, entry) is None:
            # Analysis may have been committed after the frozen design handoff.
            # Keep that provider's own chain when folding the physical lineage.
            for step in provenance["inherited_steps"].values():
                if step["directory"] in plan.retained_dirs and step.get("active_generation_id"):
                    step["provider_chain"] = provenance["lineage_chain"]
            return {
                **bounded_prior,
                "entry_step": entry,
                "end_step": plan.reset_steps[-1],
                "inherited_steps": inherited_steps,
            }
        provenance["inherited_steps"] = inherited_steps
    return provenance


def _prepare_derived_flow(
    workspace,
    plan: DerivePlan,
    through_step: str,
    *,
    source: Path,
    target: Path,
    source_workspace_id: str,
    prior_provenance: dict[str, Any] | None,
) -> None:
    from chipcompiler.analysis.qor import report_path
    from chipcompiler.data.flow.controls import project_flow_options
    from chipcompiler.data.handshake.inputs import step_inputs
    from chipcompiler.data.workspace.layout import KeplerFormalStep
    from chipcompiler.data.workspace.range import entry_golden_verilog, range_requires_def
    from chipcompiler.data.workspace.refresh import update_step_config
    from chipcompiler.engine.workspace.derive_range import bound_derived_flow
    from chipcompiler.engine.workspace.reset import (
        build_flow_for_workspace,
        prepare_steps_for_rerun,
    )
    from chipcompiler.storage.workspace import prepare_workspace_for_rerun
    from chipcompiler.tools.kepler_formal.builder import write_step_config

    # The source score summarizes outputs that are about to be invalidated.
    report_path(workspace).unlink(missing_ok=True)
    engine_flow = build_flow_for_workspace(workspace, create_step_workspaces=False)
    project_flow_options(workspace)
    if plan.mode == "bounded":
        from chipcompiler.tools.chain import iter_workspace_steps

        # Resolve the original input chain without creating directories for pruned steps.
        for record, step in iter_workspace_steps(workspace):
            if step is None:
                raise WorkspaceLifecycleError(
                    "workspace_invalid", f"Cannot resolve step layout for {record['name']}"
                )
            engine_flow.workspace_steps.append(step)
    else:
        # Tool initialization regenerates checklists and subflows, including upstream ones.
        engine_flow.create_step_workspaces(executable_steps=set(), initialize_config=False)
    provenance = _derive_provenance(workspace, plan, source, source_workspace_id, prior_provenance)
    if plan.mode == "full_reset":
        prepare_workspace_for_rerun(workspace, engine_flow, preserve_user_inputs=True)
    elif plan.mode == "bounded":
        bound_derived_flow(
            workspace,
            engine_flow,
            plan.reset_steps[0],
            through_step,
            source=source,
            pruned_dirs=plan.pruned_dirs,
        )
        _prune_derived_checklist(workspace, engine_flow.workspace_steps)
        if provenance is not None:
            design = workspace.design
            provenance["entry_inputs"] = entry_input_digests(
                workspace.directory, design.origin_verilog, design.origin_def, design.golden_verilog
            )
    else:
        start_index = len(plan.preserved_steps)
        reset_steps = engine_flow.workspace_steps[start_index:]
        if provenance is not None:
            records = workspace.flow.steps()
            entry = step_inputs(reset_steps[0]).design
            golden = entry_golden_verilog(
                workspace,
                records[start_index],
                engine_flow.workspace_steps[:start_index],
                entry=reset_steps[0],
            )
            unpublished_roles = set()
            if reset_steps[0].tool not in LEC_STEP_TOOLS and not golden.declared:
                unpublished_roles.update(("verilog", "def", "golden_verilog"))
            elif not range_requires_def(records[start_index:]):
                unpublished_roles.add("def")
            provenance["entry_inputs"] = entry_input_digests(
                source,
                relocate_input(entry.verilog, workspace.directory, source),
                relocate_input(entry.def_, workspace.directory, source),
                relocate_input(golden.path, workspace.directory, source),
                records=records,
                unpublished_roles=unpublished_roles,
            )
            # Sealed responses still name the original producer. The ledger's
            # stale check needs this proof to verify them in the staging tree.
            write_upstream_provenance(workspace.directory, provenance)
        # Rebase retained checklist evidence before save_ledger computes its digest.
        workspace.flow.data = _rewrite_json_value(
            workspace.flow.data,
            lambda value: replace_path_prefix(value, str(source), str(target)),
        )
        prepare_steps_for_rerun(workspace, engine_flow, reset_steps)
        for step in reset_steps:
            if isinstance(step, KeplerFormalStep):
                write_step_config(workspace, step)
        _prune_derived_checklist(workspace, reset_steps)
    if provenance is not None and bounded_origin(provenance):
        # Step creation leaves the shared DB configured for the last builder.
        update_step_config(workspace, engine_flow.workspace_steps[0])
        if plan.mode != "continuation":
            write_upstream_provenance(workspace.directory, provenance)


def _sweep_stale_staging(target: Path) -> None:
    """Remove staging siblings left by an interrupted derive of the same target."""
    prefix = f".{target.name}.staging-"
    for sibling in target.parent.iterdir():
        if not sibling.name.startswith(prefix) or sibling.is_symlink() or not sibling.is_dir():
            continue
        remove_workspace_copy(sibling)
        Path(f"{sibling}.lock").unlink(missing_ok=True)


def _prune_derived_checklist(workspace, reset_steps) -> None:
    from chipcompiler.data.checklist import Checklist, workspace_checklist_path

    path = workspace_checklist_path(getattr(workspace, "directory", None))
    if not path.is_file():
        return
    wiped = {str(getattr(step, "name", "")) for step in reset_steps}
    wiped.discard("")
    checklist = Checklist(path)
    kept = [
        item
        for item in checklist.data.get("checklist", [])
        if isinstance(item, dict) and str(item.get("step", "")) not in wiped
    ]
    checklist.replace(kept)
