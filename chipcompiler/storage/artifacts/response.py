"""Build the response a step worker publishes when its step finishes."""

from pathlib import Path

from chipcompiler.data.flow.check import design_states_after
from chipcompiler.data.handshake.messages import (
    DesignFiles,
    ResponseStatus,
    StepRequest,
    StepResponse,
)
from chipcompiler.data.types import AnalysisData, DesignData, flow_step_policy
from chipcompiler.data.workspace.layout import EccOutput
from chipcompiler.data.workspace.layout import WorkspaceStepBase as WorkspaceStep

from .readiness import analysis_available, input_design_states


def build_step_response(
    request: StepRequest, step: WorkspaceStep, *, succeeded: bool, declared_spef: Path | None
) -> StepResponse:
    """The response for *step*, run from *request*.

    A failed step publishes no design or analysis data, so no downstream step
    can accept its outputs. A successful one warns about each design data item
    it uses but did not have; *declared_spef* is the project's declared SPEF.
    """
    if not succeeded:
        return StepResponse(
            step=request.step,
            tool=request.tool,
            attempt_id=request.attempt_id,
            status=ResponseStatus.FAILED,
            design=DesignFiles(),
            design_states=frozenset(),
            outputs={},
            design_source=request.design_source,
            upstream=request.upstream,
            warnings=frozenset(),
        )
    policy = flow_step_policy(request.step, tool=request.tool)
    input_states = input_design_states(request)
    # Design states come with the design read; analysis data from an upstream step.
    available: set[DesignData] = {
        *input_states,
        *(
            item
            for item in policy.uses
            if isinstance(item, AnalysisData)
            and analysis_available(request, item, step, declared_spef=declared_spef)
        ),
    }
    return StepResponse(
        step=request.step,
        tool=request.tool,
        attempt_id=request.attempt_id,
        status=ResponseStatus.SUCCESS,
        design=_existing_design_files(step),
        design_states=design_states_after(request.step, input_states, tool=request.tool),
        outputs=_analysis_outputs(request, step),
        design_source=request.design_source,
        upstream=request.upstream,
        warnings=frozenset(item for item in policy.uses if item not in available),
    )


def _existing_design_files(step: WorkspaceStep) -> DesignFiles:
    output = step.output
    return DesignFiles(
        def_=_existing(output.def_),
        verilog=_existing(output.verilog),
        db=_existing(output.db),
        gds=_existing(getattr(output, "gds", None)),
    )


def _existing(path: Path | str | None) -> Path | None:
    return Path(path) if path and Path(path).exists() else None


def _analysis_outputs(
    request: StepRequest, step: WorkspaceStep
) -> dict[AnalysisData, tuple[Path, ...]]:
    outputs: dict[AnalysisData, tuple[Path, ...]] = {}
    for item in flow_step_policy(request.step, tool=request.tool).provides:
        match item:
            case AnalysisData.PARASITICS if isinstance(step.output, EccOutput):
                from chipcompiler.data.artifacts.spef import find_spef_files, ordered_spefs

                outputs[item] = (
                    tuple(ordered_spefs(find_spef_files(step.output.dir), step.output.spef))
                    if step.output.dir
                    else tuple(Path(path) for path in step.output.spef)
                )
            case AnalysisData.GOLDEN_NETLIST:
                golden = getattr(step.output, "golden_verilog", None)
                outputs[item] = (Path(golden),) if golden else ()
            case AnalysisData.POWER:
                from chipcompiler.data.artifacts.power import resolve_power_dataset

                power = resolve_power_dataset(request.directory)
                if power.is_file():
                    outputs[item] = (power,)
            case _:
                pass
    return outputs
