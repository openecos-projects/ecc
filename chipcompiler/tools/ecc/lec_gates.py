"""Post-route LEC gating for the signoff checklist.

Whether a workspace's checklist and signoff artifacts require the
post-route LEC, and which netlists the requirement compares: ledger
membership first (a workspace created with the step skipped never
requires it), then the golden/gate artifacts on disk.
"""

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
from chipcompiler.data.step import StepDirectories, recorded_step_directory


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
    step = _post_route_lec_step(workspace)
    if step is not None:
        return getattr(step.input, "golden_verilog", None), getattr(
            step.input, "gate_verilog", None
        )

    # Without a built step, retain the legacy reference for inspection only.
    design = getattr(getattr(workspace, "design", None), "name", "") or ""
    golden = getattr(getattr(workspace, "design", None), "golden_verilog", None)
    if golden is None and workspace.flow.has_step(StepEnum.SYNTHESIS):
        golden = (
            StepDirectories.of(workspace).path(StepEnum.SYNTHESIS.value)
            / "output"
            / f"{design}_synthesis.v.gz"
        )
    return golden or getattr(getattr(workspace, "design", None), "origin_verilog", None), None


def _post_route_lec_step(workspace: Workspace):
    from chipcompiler.engine.step.chain import build_workspace_step_for_info

    records = workspace.flow.steps()
    resolver = FlowInputResolver(records)
    for index, record in enumerate(records):
        step = build_workspace_step_for_info(
            workspace,
            record,
            resolver.input_source(index),
            resolver.created_step(StepEnum.SYNTHESIS.value),
        )
        if step is None:
            continue
        resolver.record(step)
        if step_name(record) == SkippableStepEnum.POST_ROUTE_LEC.value:
            return step
    return None


def _post_route_gate(workspace: Workspace) -> Path | None:
    """Gate-only view for flow input inspection."""
    return post_route_lec_netlists(workspace)[1]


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
    """Whether post_route_lec is a required, checkable step for *workspace*."""
    flow = getattr(workspace, "flow", None)
    if flow is None or not flow.has_step(StepEnum.LVS):
        return False
    # A workspace whose ledger has no post_route_lec (skipped at creation)
    # never requires it, regardless of the artifacts on disk.
    if not flow.has_step(SkippableStepEnum.POST_ROUTE_LEC):
        return False
    if any(
        step.get("name") == SkippableStepEnum.POST_ROUTE_LEC.value
        and step.get("state") == StateEnum.Skipped.value
        for step in flow.steps()
    ):
        return False
    if any(
        step.get("name") == SkippableStepEnum.POST_ROUTE_LEC.value
        and step.get("state") == StateEnum.Success.value
        for step in flow.steps()
    ):
        return True
    golden, gate = post_route_lec_netlists(workspace)
    return bool(golden and Path(golden).is_file() and gate and Path(gate).is_file())
