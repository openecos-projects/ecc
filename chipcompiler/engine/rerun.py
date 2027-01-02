#!/usr/bin/env python
"""Re-execution of persisted flow steps in an existing workspace.

Selection primitives behind ``ecc run --workspace``: resume from the first
non-successful step, re-execute a step and its persisted suffix, or run
exactly one step. Everything here drives an ``EngineFlow`` that was loaded
from an existing workspace; execution itself, including the parallel analysis
waves, stays in ``EngineFlow.run_steps``.
"""

import stat
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from chipcompiler.data.flow.policy import is_skipped_record
from chipcompiler.data.handshake.messages import ResponseStatus
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.step.cleanup import discard_step_analysis_and_checklist
from chipcompiler.data.types import StateEnum, StepEnum, is_finished_step_state
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.engine.flow.compatibility import migration_hint, require_active_flow
from chipcompiler.engine.workspace.provenance import drop_inherited_steps
from chipcompiler.storage.artifacts.handshake import clear_response, load_verified_response
from chipcompiler.storage.generation.store import (
    GenerationStore,
    evaluate_resume_eligibility,
)
from chipcompiler.storage.generation.tree import remove_workspace_tree
from chipcompiler.storage.generation.verify import (
    read_generation_head,
    verify_generation_head_and_manifest,
)
from chipcompiler.storage.ledger.writer import reset_step_record
from chipcompiler.utility.path import optional_path, path_is_within

if TYPE_CHECKING:
    from chipcompiler.engine.flow.runner import EngineFlow


class StepRunResult(NamedTuple):
    ok: bool
    executed: tuple[str, ...]
    failed: str | None = None
    failed_step_error: str | None = None


def step_resume_eligible(
    workspace_directory: Path,
    step: Mapping[str, object],
    *,
    prior_generations: Mapping[str, str | None] | None = None,
) -> tuple[bool, str | None]:
    """Return ``(eligible, verified_generation_id)`` for one persisted ledger step (F06 / R10-06).

    Pure-read: checks ledger state, step directory validity, generation pointer completeness,
    and full ``evaluate_resume_eligibility()`` checksum/manifest/provenance verification.
    """
    if not is_finished_step_state(step.get("state")):
        return False, None
    if is_skipped_record(step):
        return True, None
    try:
        directory = recorded_step_directory(step)
    except ValueError:
        return False, None
    step_dir = workspace_directory / directory
    gen_root = step_dir / ".generations"
    has_gen_key = "active_generation_id" in step
    has_sha_key = "manifest_sha256" in step
    raw_gen = step.get("active_generation_id")
    raw_sha = step.get("manifest_sha256")
    rec_gen = raw_gen if isinstance(raw_gen, str) and raw_gen.strip() else None
    rec_sha = raw_sha if isinstance(raw_sha, str) and raw_sha.strip() else None
    if has_gen_key != has_sha_key or (has_gen_key and (rec_gen is None or rec_sha is None)):
        return False, None
    has_generation_state = (
        gen_root.exists() or gen_root.is_symlink() or rec_gen is not None or rec_sha is not None
    )
    if not has_generation_state:
        legacy_rsp = load_verified_response(
            step_dir,
            expected_step=str(step.get("name") or "") or None,
            require_success=True,
        )
        return True, None if legacy_rsp is None else legacy_rsp.attempt_id
    step_name = str(step.get("name") or "step")
    store = GenerationStore(step_dir, step_name)
    decision = evaluate_resume_eligibility(
        store,
        active_generation_id=rec_gen,
        expected_manifest_sha256=rec_sha,
    )
    if not decision.eligible or decision.active_generation_id is None:
        return False, None
    if prior_generations:
        try:
            head = read_generation_head(step_dir, expected_step_id=step_name)
            if head is None:
                return False, None
            _gen_dir, manifest = verify_generation_head_and_manifest(
                step_dir, head, expected_step_id=step_name
            )
        except WorkspaceError:
            return False, None
        for upstream_step, upstream_gen in manifest.upstream_generation_ids.items():
            if (
                upstream_step in prior_generations
                and prior_generations[upstream_step] != upstream_gen
            ):
                return False, None
    return True, decision.active_generation_id


def evaluate_steps_resume_eligibility(
    workspace_directory: Path,
    steps: Sequence[Mapping[str, object]],
    *,
    end_index: int | None = None,
) -> list[tuple[bool, str | None]]:
    """Evaluate dependency-aware resume eligibility across a prefix of ledger steps (R10-06)."""
    limit = len(steps) if end_index is None else min(end_index, len(steps))
    results: list[tuple[bool, str | None]] = []
    prior_generations: dict[str, str | None] = {}
    for step in steps[:limit]:
        eligible, gen_id = step_resume_eligible(
            workspace_directory,
            step,
            prior_generations=prior_generations,
        )
        results.append((eligible, gen_id))
        step_name = step.get("name")
        if isinstance(step_name, str) and step_name:
            # R11-06: Record skipped steps as None so downstream manifests built on a prior run
            # of a now-skipped step fail dependency validation.
            prior_generations[step_name] = (
                None if is_skipped_record(step) else (gen_id if eligible else None)
            )
    return results


def selected_step_names(
    flow: "EngineFlow",
    *,
    from_step: str | None = None,
    through: str | None = None,
    only: str | None = None,
    force: bool = False,
) -> list[str]:
    """Resolve a run selector to the persisted step names it would execute."""
    steps = flow.workspace.flow.data.get("steps", [])
    workspace_dir = Path(flow.workspace.directory)
    if only is not None:
        index = _require_step_index(flow, only)
        if not force:
            eligibility = evaluate_steps_resume_eligibility(
                workspace_dir, steps, end_index=index + 1
            )
            if eligibility[index][0]:
                return []
        return [steps[index]["name"]]
    if from_step is not None:
        first = _require_step_index(flow, from_step)
        last = _through_index(flow, through) if through is not None else len(steps) - 1
        if last < first:
            raise ValueError(f"step '{through}' is before '{from_step}'")
        return [step["name"] for step in steps[first : last + 1]]
    require_active_flow(steps)
    last = _through_index(flow, through) + 1 if through is not None else len(steps)
    eligibility = evaluate_steps_resume_eligibility(workspace_dir, steps, end_index=last)
    for index, (eligible, _gen_id) in enumerate(eligibility):
        if not eligible:
            return [row["name"] for row in steps[index:last] if not is_skipped_record(row)]
    return []


def bounded_resume_names(flow: "EngineFlow", through: str) -> list[str]:
    """The default-resume selection bounded to the reconciled target's end."""
    return selected_step_names(flow, through=through)


def run_resume(
    flow: "EngineFlow",
    *,
    through: str | None = None,
    event_sink=None,
) -> StepRunResult:
    """Resume from the first non-finished step, re-executing the persisted suffix.

    *through* bounds the resume to the reconciled target's last step: a
    persisted ledger wider than the target is neither re-executed nor
    invalidated past it.
    """
    selected = selected_step_names(flow, through=through)
    if not selected:
        return StepRunResult(ok=True, executed=())
    return run_from(
        flow, selected[0], through=through, event_sink=event_sink, preserve_skipped=True
    )


def run_from(
    flow: "EngineFlow",
    name: str,
    *,
    through: str | None = None,
    event_sink=None,
    preserve_skipped: bool = False,
) -> StepRunResult:
    """Re-execute the named step and every following step in persisted order
    (at most through the *through* step when given).

    Ordinary resume sets *preserve_skipped* so deliberate exclusions remain
    Skipped while later stale steps still re-execute. An explicit selector keeps
    the historical rerun behavior, including skipped steps.
    """
    steps = flow.workspace.flow.data.get("steps", [])
    index = _require_step_index(flow, name)
    last_index = _through_index(flow, through) if through is not None else len(steps) - 1
    if last_index < index:
        raise ValueError(f"step '{through}' is before '{name}'")
    _require_steps_available(flow, last_index)
    suffix = flow.workspace_steps[index : last_index + 1]
    if preserve_skipped:
        records = steps[index : last_index + 1]
        suffix = [
            workspace_step
            for record, workspace_step in zip(records, suffix, strict=True)
            if not is_skipped_record(record)
        ]
    if not suffix:
        return StepRunResult(ok=True, executed=())
    output_dirs = _validated_output_dirs(flow.workspace, suffix)
    # A bounded rerun executes only the requested interval; later steps built
    # on it are invalidated too. Their outputs are deliberately retained until
    # the user chooses to run them.
    _invalidate_selection(flow, index, last_index, preserve_skipped=preserve_skipped)
    return _run_selected(
        flow,
        list(zip(suffix, output_dirs, strict=True)),
        event_sink=event_sink,
    )


def invalidate_from(flow: "EngineFlow", name: str) -> list[str]:
    """Persist an invalidated suffix without executing or deleting outputs."""
    index = _require_step_index(flow, name)
    _invalidate_suffix(flow, index)
    return [step["name"] for step in flow.workspace.flow.data.get("steps", [])[index:]]


def invalidate_after(flow: "EngineFlow", name: str) -> list[str]:
    """Persist an invalidated suffix without touching the named step."""
    index = _require_step_index(flow, name)
    if index + 1 >= len(flow.workspace.flow.data.get("steps", [])):
        return []
    _invalidate_suffix(flow, index + 1)
    return [step["name"] for step in flow.workspace.flow.data.get("steps", [])[index + 1 :]]


def run_only(
    flow: "EngineFlow",
    name: str,
    *,
    force: bool = False,
    event_sink=None,
) -> StepRunResult:
    """Run exactly one persisted step; a verified finished step is re-run only with force."""
    steps = flow.workspace.flow.data.get("steps", [])
    index = _require_step_index(flow, name)
    if not force:
        eligibility = evaluate_steps_resume_eligibility(
            Path(flow.workspace.directory), steps, end_index=index + 1
        )
        if eligibility[index][0]:
            return StepRunResult(ok=True, executed=())
    _require_steps_available(flow, index)
    workspace_step = flow.get_workspace_step(steps[index]["name"])
    if workspace_step is None:
        raise RuntimeError(f"step {steps[index]['name']!r} has no workspace step")
    (output_dir,) = _validated_output_dirs(flow.workspace, [workspace_step])
    _invalidate_selection(flow, index, index)
    return _run_selected(flow, [(workspace_step, output_dir)], event_sink=event_sink)


def _step_name_index(step_names: Sequence[str], name: str) -> int:
    if hint := migration_hint(name):
        raise ValueError(hint)
    for index, step_name in enumerate(step_names):
        if step_name == name:
            return index
    available = ", ".join(step_names)
    raise ValueError(f"unknown step '{name}'; available steps: {available}")


def _through_name_index(step_names: Sequence[str], name: str) -> int:
    from chipcompiler.data.types import inserted_step_kind

    index = _step_name_index(step_names, name)
    while index + 1 < len(step_names) and inserted_step_kind(step_names[index + 1]):
        index += 1
    return index


def validate_step_selection(
    step_names: Sequence[str],
    *,
    from_step: str | None = None,
    through: str | None = None,
    only: str | None = None,
) -> None:
    """Validate explicit run selectors against *step_names* without mutating flow state."""
    if only is not None:
        _step_name_index(step_names, only)
        return
    if through is not None and from_step is None:
        _through_name_index(step_names, through)
    if from_step is not None:
        first = _step_name_index(step_names, from_step)
        if through is not None:
            last = _through_name_index(step_names, through)
            if last < first:
                raise ValueError(f"step '{through}' is before '{from_step}'")


def _require_step_index(flow: "EngineFlow", name: str) -> int:
    steps = flow.workspace.flow.data.get("steps", [])
    index = _step_name_index([str(step.get("name", "")) for step in steps], name)
    require_active_flow(steps)
    return index


def _through_index(flow: "EngineFlow", name: str) -> int:
    """The index of the step that ends a range: *name*, or the last inserted
    step right after it (``--to cts`` includes ``lec@cts``, the check of cts)."""
    step_names = [str(step.get("name", "")) for step in flow.workspace.flow.data.get("steps", [])]
    return _through_name_index(step_names, name)


def _require_steps_available(flow: "EngineFlow", last_index: int) -> None:
    """Require flow steps up to last_index to align 1:1 with workspace_steps.

    The input chain of a step is built from its predecessor's outputs, so a
    step that failed to create (e.g. missing tool) silently shifts the
    inputs of every following step.
    """
    created = [step.name for step in flow.workspace_steps]
    for index, step in enumerate(flow.workspace.flow.data.get("steps", [])[: last_index + 1]):
        if index >= len(created) or created[index] != step["name"]:
            raise ValueError(f"step is unavailable in this workspace: {step['name']}")


def _invalidate_suffix(
    flow: "EngineFlow",
    index: int,
    last_index: int | None = None,
    *,
    preserve_skipped: bool = False,
) -> None:
    """Mark the steps from index on as Unstart, persisted before any deletion.

    *last_index* bounds the invalidation to the reconciled target: steps
    beyond it keep their state and outputs.
    """
    previous_data = deepcopy(flow.workspace.flow.data)
    steps = flow.workspace.flow.data.get("steps", [])
    end = len(steps) if last_index is None else last_index + 1
    invalidated_names = []
    try:
        for step in steps[index:end]:
            if preserve_skipped and is_skipped_record(step):
                continue
            reset_step_record(step)
            invalidated_names.append(str(step.get("name", "")))
        saved = flow.save()
    except Exception:
        flow.workspace.flow.data = previous_data
        raise
    if not saved:
        flow.workspace.flow.data = previous_data
        raise ValueError("failed to persist step invalidation; refusing to modify outputs")
    drop_inherited_steps(flow.workspace.directory, invalidated_names)


def _invalidate_selection(
    flow: "EngineFlow", first: int, last: int, *, preserve_skipped: bool = False
) -> None:
    """Mark steps *first*..*last* Unstart, and every later step built on them.

    With *preserve_skipped*, deliberately Skipped steps keep their state and
    response: they are not rerun, and nothing reads their outputs.

    A later step keeps its results only when its rsp.json shows that nothing it
    read came from an invalidated step; a step without a readable response is
    invalidated, as positional invalidation always did. Once the invalidation
    is persisted, the selected steps' responses are removed before any of
    their outputs are deleted.
    """
    previous_data = deepcopy(flow.workspace.flow.data)
    steps = flow.workspace.flow.data.get("steps", [])
    root = Path(flow.workspace.directory)
    invalidated: set[str] = set()
    invalidated_names: list[str] = []
    try:
        for index in range(first, len(steps)):
            if preserve_skipped and is_skipped_record(steps[index]):
                continue
            directory = recorded_step_directory(steps[index])
            if index > last and not _built_on(root / directory, invalidated):
                continue
            reset_step_record(steps[index])
            invalidated.add(directory)
            invalidated_names.append(str(steps[index].get("name", "")))
        saved = flow.save()
    except Exception:
        flow.workspace.flow.data = previous_data
        raise
    if not saved:
        flow.workspace.flow.data = previous_data
        raise ValueError("failed to persist step invalidation; refusing to modify outputs")
    drop_inherited_steps(flow.workspace.directory, invalidated_names)
    for step in steps[first : last + 1]:
        if preserve_skipped and is_skipped_record(step):
            continue
        clear_response(root / recorded_step_directory(step))


def _built_on(step_directory: Path, invalidated: set[str]) -> bool:
    """Whether the step may have read anything from the *invalidated* step directories."""
    response = load_verified_response(step_directory, require_success=True)
    if response is None or response.status is not ResponseStatus.SUCCESS:
        return True
    links = list(response.upstream.values())
    if response.design_source is not None:
        links.append(response.design_source)
    return any(link.step_directory in invalidated for link in links)


def _run_selected(
    flow: "EngineFlow",
    selected: list[tuple[WorkspaceStep, Path]],
    *,
    event_sink=None,
) -> StepRunResult:
    """Run selected steps through the shared Engine execution contract."""
    # a new selection must not inherit a DB positioned by an earlier run
    if flow.engine_db is not None:
        flow.engine_db.close()

    output_dirs = {workspace_step.name: output_dir for workspace_step, output_dir in selected}

    class PreparedFlow:
        workspace = flow.workspace
        max_parallel_steps = getattr(flow, "max_parallel_steps", None)

        def get_workspace_step(self, step_id):
            return flow.get_workspace_step(step_id)

        def run_steps(self, *, steps, rerun=False, observer=None):
            # Wave grouping, dispatch and the begin/end step sections belong to
            # the flow; each step's output is reset right before it runs.
            return flow.run_steps(
                steps=steps,
                rerun=rerun,
                observer=observer,
                prepare_step=lambda step: _reset_step_artifacts(
                    step, output_dirs[step.name], workspace=flow.workspace
                ),
            )

    from chipcompiler.engine.execution import ExecutionPlan, execute

    result = execute(
        PreparedFlow(),
        ExecutionPlan(intent="rerun", step_ids=tuple(output_dirs)),
        event_sink=event_sink,
    )
    executed = result.executed_steps or _successful_prefix(
        flow,
        selected,
        succeeded=result.succeeded,
    )
    return StepRunResult(
        ok=result.succeeded,
        executed=executed,
        failed_step_error=result.failed_step_error,
        failed=result.failed_step
        or (
            None
            if result.succeeded
            else tuple(output_dirs)[min(len(executed), len(output_dirs) - 1)]
        ),
    )


def _successful_prefix(flow, selected, *, succeeded: bool) -> tuple[str, ...]:
    if succeeded:
        return tuple(step.name for step, _output_dir in selected)
    persisted = getattr(getattr(flow.workspace, "flow", None), "data", {})
    states = {
        str(step.get("name")): step.get("state")
        for step in persisted.get("steps", [])
        if isinstance(step, dict)
    }
    completed = []
    for step, _output_dir in selected:
        if states.get(step.name) != StateEnum.Success.value:
            break
        completed.append(step.name)
    return tuple(completed)


def _validated_output_dirs(workspace: Workspace, steps: list[WorkspaceStep]) -> list[Path]:
    """Validate that each step output is its canonical ``<step_dir>/output`` dir.

    All targets are validated before any deletion or state change happens.
    """
    root = Path(workspace.directory).resolve()
    output_dirs = []
    for step in steps:
        step_directory = getattr(step, "directory", None)
        output_dir = getattr(step.output, "dir", None)
        if not step_directory or not output_dir:
            raise ValueError(f"step output directory is missing: {step.name}")
        step_directory = Path(step_directory)
        output_dir = Path(output_dir)
        if step_directory.is_symlink() or output_dir.is_symlink():
            raise ValueError(f"step output must not be a symlink: {output_dir}")
        resolved = output_dir.resolve()
        if (
            resolved == root
            or not path_is_within(resolved, root)
            or resolved != step_directory.resolve() / "output"
        ):
            raise ValueError(
                f"step output is not the canonical workspace output directory: {output_dir}"
            )
        output_dirs.append(resolved)
    return output_dirs


def _detach_shared_data(directory: Path) -> None:
    """Drop inherited data files before a tool can truncate a shared inode."""
    if directory.is_symlink():
        raise ValueError(f"step data must not be a symlink: {directory}")
    if not directory.exists():
        return
    for path in directory.iterdir():
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            _detach_shared_data(path)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            path.unlink()


def _reset_step_artifacts(step: WorkspaceStep, output_dir: Path, *, workspace: Workspace) -> None:
    """Invalidate results only when the selected step is about to execute."""
    from chipcompiler.engine.workspace.reset import _reset_step_subflow

    directory = output_dir.parent  # Already validated against step.directory.
    _detach_shared_data(directory / "data")
    if step.name == StepEnum.RCX.value:
        from chipcompiler.tools.ecc.rcx_artifacts import discard_rcx_summary

        discard_rcx_summary(workspace, step, step_root=directory)

    _reset_output_dir(output_dir)
    subflow = optional_path(getattr(getattr(step, "subflow", None), "path", None))
    if (
        subflow is not None
        and not subflow.is_symlink()
        and subflow.parent.resolve() == directory
        and subflow.is_file()
    ):
        _reset_step_subflow(step)

    if step.name == StepEnum.STA.value:
        from chipcompiler.tools.ecc.sta_artifacts import discard_sta_step_artifacts

        discard_sta_step_artifacts(step, workspace=workspace, clear_corner_logs=True)
    else:
        discard_step_analysis_and_checklist(step)


def _reset_output_dir(output_dir: Path) -> None:
    if output_dir.exists():
        remove_workspace_tree(output_dir)
    output_dir.mkdir(parents=True)
