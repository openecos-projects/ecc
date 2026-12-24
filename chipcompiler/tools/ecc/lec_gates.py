"""Local LEC requirements and netlists wired by the execution chain."""

from pathlib import Path

from chipcompiler.data import (
    ADVISORY_FLOW_STEPS,
    FlowStepCategory,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
    inserted_step_kind,
)
from chipcompiler.data.flow.policy import (
    FlowInputResolver,
    ledger_category,
    step_name,
)
from chipcompiler.data.step import recorded_step_directory


def latest_pnr_output(workspace: Workspace, suffix: str) -> Path | None:
    """Return the latest PNR output matching *suffix* before checker steps."""
    workspace_dir = workspace.directory
    candidate = None
    for flow_step in workspace.flow.steps():
        name = flow_step.get("name")
        # The category reader validates the name against the policy table, so
        # an unregistered step never silently reads as a PNR artifact source.
        if ledger_category(flow_step) != FlowStepCategory.PNR:
            continue
        tool = flow_step.get("tool")
        if not tool or not name or name in ADVISORY_FLOW_STEPS:
            continue
        output_dir = workspace_dir / recorded_step_directory(flow_step) / "output"
        matches = sorted(output_dir.glob(f"*{suffix}"))
        if matches:
            candidate = matches[-1]
    return candidate


def post_route_lec_netlists(workspace: Workspace) -> tuple[Path | None, Path | None]:
    """(golden, gate) netlists the post-route LEC proof compares."""
    from chipcompiler.engine.step.chain import build_workspace_step_for_info

    records = workspace.flow.steps()
    resolver = FlowInputResolver(records)
    for index, record in enumerate(records):
        synthesis = resolver.created_step(StepEnum.SYNTHESIS.value)
        step = build_workspace_step_for_info(
            workspace, record, resolver.input_source(index), synthesis
        )
        if step is None:
            continue
        resolver.record(step)
        if step_name(record) == SkippableStepEnum.POST_ROUTE_LEC.value:
            return getattr(step.input, "golden_verilog", None), getattr(
                step.input, "gate_verilog", None
            )
    return None, None


def inserted_lec_results(workspace: Workspace) -> dict[str, Path]:
    """The result JSON of every inserted LEC check (``lec@cts``) the ledger records."""
    design = getattr(getattr(workspace, "design", None), "name", "") or ""
    flow = getattr(workspace, "flow", None)
    return {
        name: Path(workspace.directory)
        / recorded_step_directory(record)
        / "output"
        / f"{design}_{name}_result.json"
        for record in (flow.steps() if flow is not None else [])
        if isinstance(name := record.get("name"), str) and inserted_step_kind(name) is not None
    }


def requires_post_route_lec(workspace: Workspace) -> bool:
    """An executed check or a declared golden remains required even after file loss."""
    record = workspace.flow.get_step(SkippableStepEnum.POST_ROUTE_LEC.value)
    if not record or record.get("state") == StateEnum.Skipped.value:
        return False
    if record.get("state") in (StateEnum.Success.value, StateEnum.Incomplete.value):
        return True
    if workspace.design.golden_verilog or (record.get("info") or {}).get("golden_verilog"):
        return True
    golden, gate = post_route_lec_netlists(workspace)
    return all(path and (Path(workspace.directory) / path).is_file() for path in (golden, gate))
