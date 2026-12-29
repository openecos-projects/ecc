"""Local LEC requirements and netlists wired by the execution chain."""

from pathlib import Path

from chipcompiler.analysis.signoff.gates import checklist_item, path_text
from chipcompiler.data.artifacts.names import output_verilog_path
from chipcompiler.data.flow.chain import input_verilog_source
from chipcompiler.data.flow.policy import (
    ledger_category,
    step_name,
)
from chipcompiler.data.step import StepDirectories, recorded_step_directory
from chipcompiler.data.types import (
    ADVISORY_FLOW_STEPS,
    FlowStepCategory,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    inserted_step_kind,
)
from chipcompiler.data.workspace.models import Workspace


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
    design = getattr(getattr(workspace, "design", None), "name", "") or ""
    # A step-local reference takes precedence over the workspace default,
    # as it does in select_chain_inputs during execution.
    gate = _post_route_gate(workspace)
    for record in workspace.flow.steps():
        if step_name(record) == SkippableStepEnum.POST_ROUTE_LEC.value:
            if explicit := (record.get("info") or {}).get("golden_verilog"):
                return workspace.directory / explicit, gate
            break
    golden = getattr(getattr(workspace, "design", None), "golden_verilog", None)
    if golden is None and workspace.flow.has_step(StepEnum.SYNTHESIS):
        golden = (
            StepDirectories.of(workspace).path(StepEnum.SYNTHESIS.value)
            / "output"
            / f"{design}_synthesis.v.gz"
        )
    return golden or getattr(getattr(workspace, "design", None), "origin_verilog", None), gate


def _post_route_gate(workspace: Workspace) -> Path | None:
    """Resolve the same ledger source as execution without initializing tool builders."""
    records = workspace.flow.steps()
    for index, record in enumerate(records):
        if step_name(record) == SkippableStepEnum.POST_ROUTE_LEC.value:
            source = input_verilog_source(records, index)
            if source is None:
                return workspace.design.origin_verilog
            directory = StepDirectories.of(workspace).path(source)
            return output_verilog_path(directory, workspace.design.name, source)
    return None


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


def lec_artifact_items(
    workspace: Workspace,
    step_name: str,
    result_json: Path | str | None,
    golden_verilog: Path | str | None = None,
    gate_verilog: Path | str | None = None,
) -> list[dict]:
    from chipcompiler.tools.lec_result import lec_result_status

    status = lec_result_status(
        result_json,
        golden_verilog=golden_verilog,
        gate_verilog=gate_verilog,
        base_dir=workspace.directory,
    )
    return lec_result_items(step_name, status, path_text(workspace, result_json))


def lec_result_items(step_name: str, status: str, result_path: str | None) -> list[dict]:
    if status == "proven":
        state, summary = "pass", "LEC proved equivalence."
    elif status == "stale":
        state = "failed"
        summary = "LEC proof is stale; golden or gate netlist changed."
    elif status in ("missing", "unavailable"):
        state, summary = "failed", "Required LEC evidence is unavailable."
    else:
        state, summary = "failed", "LEC did not prove equivalence."
    return [
        checklist_item(
            item_id=f"artifact.{step_name.lower()}.result",
            step=step_name,
            category="artifact",
            owner="checklist",
            policy="block",
            state=state,
            title="LEC result",
            summary=summary,
            source={"kind": "output", "path": result_path},
            evidence=[{"kind": "output", "path": result_path}] if result_path else [],
        )
    ]
