"""Input projection from a built workspace step."""

from pathlib import Path

from chipcompiler.data.types import LEC_STEP_TOOLS
from chipcompiler.data.workspace.layout import LecInput
from chipcompiler.data.workspace.layout import WorkspaceStepBase as WorkspaceStep

from .messages import DesignFiles, StepInputs


def step_inputs(workspace_step: WorkspaceStep) -> StepInputs:
    """The input files a created step was built from.

    Builders record their inputs on ``step.input``; LEC steps keep the gate
    netlist as ``gate_verilog`` and the golden argument as ``db``, so rebuilding
    a step from these inputs gives the same step.
    """
    step_input = workspace_step.input
    if workspace_step.tool in LEC_STEP_TOOLS and isinstance(step_input, LecInput):
        return StepInputs(
            design=DesignFiles(
                def_=step_input.def_,
                verilog=step_input.gate_verilog,
                gds=_path(step_input.gds),
            ),
            golden_verilog=_path(step_input.db),
        )
    return StepInputs(
        design=DesignFiles(
            def_=step_input.def_,
            verilog=step_input.verilog,
            db=_path(step_input.db),
            gds=_path(step_input.gds),
        )
    )


def _path(value: Path | str | None) -> Path | None:
    return Path(value) if value else None
