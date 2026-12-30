"""Build steps for inspection with the same design inputs as the flow runner."""

from pathlib import Path

from chipcompiler.data.flow.chain import StepChainInputs, select_chain_inputs
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.policy import FlowInputResolver
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccOutput
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.registry import load_builder


def chain_inputs(
    workspace: Workspace,
    record: FlowStepEntry,
    source: WorkspaceStep | None,
    synthesis: WorkspaceStep | None,
) -> StepChainInputs:
    def synthesis_input(step: WorkspaceStep) -> Path | None:
        from chipcompiler.tools.yosys.builder import synthesis_rtl

        return synthesis_rtl(workspace, step)

    return select_chain_inputs(
        workspace.design,
        record,
        source,
        synthesis,
        workspace_dir=workspace.directory,
        synthesis_rtl=synthesis_input,
    )


def build_workspace_step_for_info(
    workspace, flow_step: FlowStepEntry, input_source, synthesis=None
):
    """Build the step for *flow_step*, wiring *input_source* (None = origin)."""
    step_name = flow_step.get("name")
    tool = flow_step.get("tool")
    if not step_name or not tool:
        return None
    inputs = chain_inputs(workspace, flow_step, input_source, synthesis)
    builder = load_builder(tool)
    if builder is None or not hasattr(builder, "build_step"):
        return None
    return builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=inputs.def_,
        input_verilog=inputs.verilog,
        input_db=inputs.db,
        **({"golden_verilog": inputs.golden_verilog} if inputs.golden_verilog is not None else {}),
        step_directory=Path(workspace.directory) / recorded_step_directory(flow_step),
        input_gds=inputs.gds,
    )


def apply_info_spef_override(flow_step: FlowStepEntry, workspace_step) -> None:
    """Apply a persisted ``info.spef`` override to an STA step's output."""
    step_info = flow_step.get("info") or {}
    if (
        str(flow_step.get("name", "")) == StepEnum.STA.value
        and step_info.get("spef")
        and isinstance(workspace_step.output, EccOutput)
    ):
        workspace_step.output.spef = [Path(step_info["spef"])]


def iter_workspace_steps(workspace):
    """Yield ``(flow_step, workspace_step)`` pairs in ledger order.

    The chain is walked once: each step builds on the previous successfully
    built step. A step whose tool builder cannot be constructed yields
    ``None`` without nulling the steps after it.
    """
    flow = getattr(workspace, "flow", None)
    if flow is None:
        return
    records = flow.steps()
    resolver = FlowInputResolver(records)
    for index, flow_step in enumerate(records):
        try:
            workspace_step = build_workspace_step_for_info(
                workspace,
                flow_step,
                resolver.input_source(index),
                resolver.created_step(StepEnum.SYNTHESIS.value),
            )
        except (ImportError, AttributeError, TypeError, ValueError):
            workspace_step = None
        yield flow_step, workspace_step
        if workspace_step is not None:
            resolver.record(workspace_step)
