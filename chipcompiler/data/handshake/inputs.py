"""Input projection from a built workspace step."""

from pathlib import Path

from chipcompiler.data.types import LEC_STEP_TOOLS
from chipcompiler.data.workspace.layout import LecInput
from chipcompiler.data.workspace.layout import WorkspaceStepBase as WorkspaceStep

from .messages import DesignFiles, StepInputs


def step_inputs(workspace_step: WorkspaceStep) -> StepInputs:
    """The input files a created step was built from.

    Builders record their inputs on ``step.input``; LEC steps keep the gate
    netlist as ``gate_verilog`` and carry the golden netlist separately from
    the physical database.
    """
    step_input = workspace_step.input
    if workspace_step.tool in LEC_STEP_TOOLS and isinstance(step_input, LecInput):
        return StepInputs(
            design=DesignFiles(
                def_=step_input.def_,
                verilog=step_input.gate_verilog,
                # Older builders also store the golden netlist in the database slot.
                db=_path(step_input.db) if step_input.db != step_input.golden_verilog else None,
                gds=_path(step_input.gds),
            ),
            golden_verilog=step_input.golden_verilog,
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
