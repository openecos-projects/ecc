#!/usr/bin/env python
"""Derive a fresh-identity Workspace copy from an existing Workspace."""

import re
import shutil
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any

from chipcompiler.data.workspace.config_manifest import (
    refresh_relocated_derived_configs,
    unmodified_derived_configs,
)
from chipcompiler.engine.snapshot.store import (
    SNAPSHOT_FILENAME,
    STALE_SNAPSHOT_FILENAME,
    create_engineering_snapshot,
)
from chipcompiler.engine.workspace.clone import copy_workspace_tree
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    command_retry_matches,
    workspace_command_fingerprint,
    write_workspace_command,
)
from chipcompiler.engine.workspace.paths import (
    _rewrite_json_value,
    replace_path_prefix,
    rewrite_workspace_json_paths,
    rewrite_workspace_tcl_paths,
)
from chipcompiler.engine.workspace.provenance import (
    UPSTREAM_PROVENANCE_FILENAME,
    build_upstream_provenance,
    read_upstream_provenance,
    write_upstream_provenance,
)
from chipcompiler.project.runtime_processes import is_run_history_file
from chipcompiler.utility.path import path_is_within

_REPLAY_VIEW_FILENAME = "replay-view.json"
_RUNTIME_COMMANDS_FILENAME = "runtime-commands.json"
_WORKSPACE_COMMANDS_FILENAME = "workspace-commands.json"

WorkspacePublisher = Callable[[Callable[[], AbstractContextManager[Any]]], Any]


def _validate_fork_steps(source: Path) -> set[str]:
    """Check ownership before copytree follows links or reset removes any step's outputs."""
    from chipcompiler.data.flow.document import load_flow_document
    from chipcompiler.data.step import recorded_step_directory

    names: set[str] = set()
    reserved = {"home", "origin", "config", "log", "defview", ".agent"}
    directories: set[str] = set()
    for record in load_flow_document(source / "home/flow.json").get("steps", []):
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
    return directories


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
    hardlink_top_dirs: frozenset[str] = frozenset(),
    reset_dirs: frozenset[str] = frozenset(),
    prepare_workspace: Callable[[Any], None] | None = None,
    rewrite_target: Callable[[Path, Path], None] | None = None,
    commit_workspace: WorkspacePublisher | None = None,
) -> Any:
    """Copy ``source_directory`` into a staged sibling, snapshot, and atomically publish.

    Excludes source-private ``.agent`` trees, per-run ``log/`` history, and
    transient command/snapshot markers. Callers supply domain-specific hooks
    for staging preparation, flow reset, and path rewriting. A caller that
    registers the copy can wrap publication and registration in its own lock.
    """
    from chipcompiler.data import load_workspace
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
    locks = sorted((source, target), key=str) if blocking else (source, target)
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
        step_dirs = _validate_fork_steps(source)
        staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.staging-", dir=target.parent))
        staging.rmdir()
        try:

            def ignore_source_history(path: str, names: list[str]) -> list[str]:
                directory = Path(path)
                if directory == source:
                    return [".agent"]
                if directory.parent == source and directory.name in step_dirs:
                    return [
                        name
                        for name in names
                        if re.fullmatch(r"route-stale-(report|analysis|feature)-[0-9]+", name)
                        or (
                            directory.name in reset_dirs
                            and name in {"output", "data", "feature", "analysis", "report", "log"}
                            and (directory / name).is_dir()
                        )
                    ]
                # The new workspace starts at revision one. Inherit committed geometry,
                # never the parent's undo stack or its pre-edit snapshots.
                if (
                    directory.name == "output"
                    and directory.parent.parent == source
                    and directory.parent.name in step_dirs
                ):
                    return [
                        name
                        for name in names
                        if name == "route-history.json"
                        or re.fullmatch(r"route-before-[0-9]+\.edb", name)
                    ]
                if directory == source / "home":
                    return [
                        name
                        for name in names
                        if name == _REPLAY_VIEW_FILENAME
                        or re.fullmatch(r"route-stale-(qor|checklist)-[0-9]+\.json", name)
                    ]
                if directory == source / "log":
                    return [name for name in names if is_run_history_file(name)]
                return []

            copy_workspace_tree(
                source,
                staging,
                hardlink_top_dirs=hardlink_top_dirs,
                ignore=ignore_source_history,
            )
            home = staging / "home"
            for name in (
                STALE_SNAPSHOT_FILENAME,
                _RUNTIME_COMMANDS_FILENAME,
                _WORKSPACE_COMMANDS_FILENAME,
                UPSTREAM_PROVENANCE_FILENAME,
            ):
                (home / name).unlink(missing_ok=True)

            workspace = load_workspace(staging)
            if workspace is None:
                raise WorkspaceLifecycleError(
                    "workspace_invalid", f"Workspace cannot be opened: {source}"
                )
            if prepare_workspace is not None:
                prepare_workspace(workspace)

            snapshot = create_engineering_snapshot(
                workspace, workspace_id=target_workspace_id or None, cause=cause
            )
            if rewrite_target is not None:
                rewrite_target(staging, target)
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
                    shutil.rmtree(target)
                    raise

            if commit_workspace is not None:
                return commit_workspace(publish)
            with publish() as derived:
                return derived
        finally:
            shutil.rmtree(staging, ignore_errors=True)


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
    if not (source / "home" / SNAPSHOT_FILENAME).is_file():
        raise WorkspaceLifecycleError(
            "workspace_invalid", f"Workspace has no Engineering Snapshot: {source}"
        )

    command_spec = {
        "directory": str(source),
        "targetDirectory": str(target),
        "resetFromStep": reset_from_step,
        **({"throughStep": through_step} if through_step else {}),
        **({"bounded": bounded} if bounded is not None else {}),
        **({"stepSubprocess": step_subprocess} if step_subprocess is not None else {}),
    }
    prior_provenance = read_upstream_provenance(source)
    source_id = source_workspace_id or source.name
    hardlink_top_dirs, reset_dirs = _plan_copy_dirs(
        source,
        reset_from_step=reset_from_step,
        through_step=through_step,
        bounded=bounded,
    )

    def prepare_workspace(workspace: Any) -> None:
        _prepare_derived_flow(
            workspace,
            reset_from_step,
            through_step,
            source=source,
            target=target,
            bounded=bounded,
            source_workspace_id=source_id,
            source_workspace_path=source,
            prior_provenance=prior_provenance,
        )
        if step_subprocess is not None:
            from chipcompiler.data.workspace.execution import save_step_subprocess

            save_step_subprocess(workspace.flow, value=step_subprocess)

    def rewrite_target(staging: Path, published: Path) -> None:
        clean_configs = unmodified_derived_configs(staging)
        rewritten = rewrite_workspace_json_paths(
            staging,
            lambda value: replace_path_prefix(
                replace_path_prefix(value, str(source), str(published)),
                str(staging),
                str(published),
            ),
        )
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
        hardlink_top_dirs=hardlink_top_dirs,
        reset_dirs=reset_dirs,
        prepare_workspace=prepare_workspace,
        rewrite_target=rewrite_target,
        commit_workspace=commit_workspace,
    )


def _use_bounded_derive(step_names: list[str], through_step: str, *, bounded: bool | None) -> bool:
    if not through_step:
        return False
    if bounded is True:
        return True
    from chipcompiler.data import StepEnum, inserted_step_kind

    terminal_steps = [name for name in step_names if not inserted_step_kind(name)]
    return not (
        terminal_steps
        and through_step == StepEnum.HARDEN.value
        and terminal_steps[-1] == StepEnum.HARDEN.value
    )


def _plan_copy_dirs(
    source: Path,
    *,
    reset_from_step: str,
    through_step: str,
    bounded: bool | None,
) -> tuple[frozenset[str], frozenset[str]]:
    if not reset_from_step:
        return frozenset(), frozenset()
    from chipcompiler.data import StateEnum
    from chipcompiler.data.flow.document import load_flow_document
    from chipcompiler.data.step import recorded_step_directory

    try:
        document = load_flow_document(source / "home" / "flow.json")
    except Exception:
        return frozenset(), frozenset()
    records = document.get("steps", [])
    if not isinstance(records, list):
        return frozenset(), frozenset()
    step_names = [
        str(record.get("name", ""))
        for record in records
        if isinstance(record, dict) and record.get("name")
    ]
    if reset_from_step not in step_names:
        return frozenset(), frozenset()
    start_index = step_names.index(reset_from_step)
    use_bounded = _use_bounded_derive(step_names, through_step, bounded=bounded)
    dirs: set[str] = set()
    for record in records[:start_index]:
        if not isinstance(record, dict) or record.get("state") != StateEnum.Success.value:
            continue
        try:
            dirs.add(recorded_step_directory(record))
        except ValueError:
            continue
    if not use_bounded:
        dirs.add("origin")
    suffix = frozenset(recorded_step_directory(row) for row in records[start_index:])
    return frozenset(dirs), suffix


def _prepare_derived_flow(
    workspace,
    reset_from_step: str,
    through_step: str,
    *,
    source: Path | None = None,
    target: Path | None = None,
    bounded: bool | None = None,
    source_workspace_id: str = "",
    source_workspace_path: Path | None = None,
    prior_provenance: dict[str, Any] | None = None,
) -> None:
    from chipcompiler.analysis.qor import report_path
    from chipcompiler.data import StepEnum
    from chipcompiler.engine.workspace.reset import (
        build_flow_for_workspace,
        prepare_steps_for_rerun,
    )

    # The source score summarizes outputs that are about to be invalidated.
    report_path(workspace).unlink(missing_ok=True)
    # Tool initialization regenerates checklists and subflows, including upstream ones.
    engine_flow = build_flow_for_workspace(workspace, create_step_workspaces=False)
    engine_flow.create_step_workspaces(executable_steps=set(), initialize_config=False)
    step_names = [str(getattr(step, "name", "")) for step in engine_flow.workspace_steps]
    use_bounded = _use_bounded_derive(step_names, through_step, bounded=bounded)
    if use_bounded:
        from chipcompiler.engine.workspace.derive_range import bound_derived_flow, bounded_indices

        start, end = bounded_indices(step_names, reset_from_step, through_step)
        inherited_names = step_names[:start]
        prior_inherited = (
            build_upstream_provenance(
                workspace,
                mode="bounded",
                source_workspace_id=source_workspace_id,
                source_workspace_path=source_workspace_path or Path(workspace.directory),
                branch_step=reset_from_step or step_names[start],
                entry_step=step_names[start],
                end_step=step_names[end],
                inherited_step_names=inherited_names,
                prior_provenance=prior_provenance,
            )
            if source_workspace_path is not None
            else None
        )
        bound_derived_flow(workspace, engine_flow, reset_from_step, through_step)
        _prune_derived_checklist(workspace, engine_flow.workspace_steps)
        if prior_inherited is not None and source_workspace_path is not None:
            provenance = build_upstream_provenance(
                workspace,
                mode="bounded",
                source_workspace_id=source_workspace_id,
                source_workspace_path=source_workspace_path,
                branch_step=reset_from_step or step_names[start],
                entry_step=step_names[start],
                end_step=step_names[end],
                inherited_step_names=(),
                entry_verilog=getattr(workspace.design, "origin_verilog", None),
                entry_def=getattr(workspace.design, "origin_def", None),
                golden_verilog=getattr(workspace.design, "golden_verilog", None),
                prior_provenance=prior_provenance,
            )
            provenance["inherited_steps"] = prior_inherited["inherited_steps"]
            write_upstream_provenance(workspace.directory, provenance)
    elif reset_from_step:
        reset_steps = _reset_step_suffix(engine_flow, reset_from_step)
        if source is not None and target is not None:
            # Retained checklist evidence can contain absolute paths. Rebase them
            # before save_ledger computes the digest shared with the snapshot.
            workspace.flow.data = _rewrite_json_value(
                workspace.flow.data,
                lambda value: replace_path_prefix(value, str(source), str(target)),
            )
        start_index = len(engine_flow.workspace_steps) - len(reset_steps)
        inherited_names = step_names[:start_index]
        entry_step_obj = reset_steps[0]
        entry_verilog = getattr(getattr(entry_step_obj, "input", None), "verilog", None)
        entry_def = getattr(getattr(entry_step_obj, "input", None), "def_", None)
        golden_verilog = getattr(workspace.design, "golden_verilog", None)
        if golden_verilog is None:
            for step in engine_flow.workspace_steps[:start_index]:
                if getattr(step, "name", "") == StepEnum.SYNTHESIS.value:
                    candidate = getattr(getattr(step, "output", None), "verilog", None)
                    if candidate is not None and Path(candidate).is_file():
                        golden_verilog = Path(candidate)
                    break
        prepare_steps_for_rerun(workspace, engine_flow, reset_steps)
        _prune_derived_checklist(workspace, reset_steps)
        if inherited_names and source_workspace_path is not None:
            provenance = build_upstream_provenance(
                workspace,
                mode="continuation",
                source_workspace_id=source_workspace_id,
                source_workspace_path=source_workspace_path,
                branch_step=reset_from_step,
                entry_step=reset_from_step,
                end_step=step_names[-1] if step_names else reset_from_step,
                inherited_step_names=inherited_names,
                entry_verilog=entry_verilog,
                entry_def=entry_def,
                golden_verilog=golden_verilog,
                prior_provenance=prior_provenance,
            )
            write_upstream_provenance(workspace.directory, provenance)
    else:
        from chipcompiler.data import prepare_workspace_for_rerun

        prepare_workspace_for_rerun(workspace, engine_flow, preserve_user_inputs=True)


def _sweep_stale_staging(target: Path) -> None:
    """Remove staging siblings left by an interrupted derive of the same target."""
    prefix = f".{target.name}.staging-"
    for sibling in target.parent.iterdir():
        if not sibling.name.startswith(prefix) or sibling.is_symlink() or not sibling.is_dir():
            continue
        shutil.rmtree(sibling)
        Path(f"{sibling}.lock").unlink(missing_ok=True)


def _reset_step_suffix(engine_flow, reset_from_step: str) -> list:
    identity = str(reset_from_step)
    workspace_steps = list(getattr(engine_flow, "workspace_steps", []))
    index = next(
        (
            position
            for position, step in enumerate(workspace_steps)
            if str(getattr(step, "name", "")) == identity
        ),
        -1,
    )
    if index < 0:
        raise WorkspaceLifecycleError(
            "flow_step_not_found", f"Flow Step not found: {reset_from_step}"
        )
    return workspace_steps[index:]


def _prune_derived_checklist(workspace, reset_steps) -> None:
    from chipcompiler.data import Checklist, workspace_checklist_path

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
