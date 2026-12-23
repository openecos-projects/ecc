"""STA templates and step requests for signoff tests."""

from pathlib import Path

from chipcompiler.data import PDK, EccStep, StepEnum
from chipcompiler.data.handshake import StepInputs, StepRequest, write_request
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.timing_constraints import timing_scenarios
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.sta_qor import temperature_token
from test.flow_fixture import publish_response


def sta_config(version: str = "v2", **overrides):
    configs = Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc/configs"
    config = tool_config(configs, "sta_ecc.json", PDK(name="ics55", version=version))
    return {**config, **overrides}


def _write_request(workspace_dir, step: EccStep, upstream):
    assert step.directory is not None
    write_request(
        StepRequest(
            workspace_directory=workspace_dir,
            step=step.name,
            tool="ecc",
            step_directory=step.directory.name,
            attempt_id=f"attempt-{step.name}",
            inputs=StepInputs(),
            design_source=None,
            upstream=upstream,
            final_step=False,
            layout_image=False,
        )
    )


def signoff_step(workspace, name: StepEnum):
    step = build_step(workspace, name.value, input_def=None, input_verilog=None)
    build_step_space(step)
    output = workspace.directory / "rcx_ecc/output"
    output.mkdir(parents=True)
    for scenario in timing_scenarios(workspace):
        temp = temperature_token(scenario.temperature)
        (output / f"{workspace.design.top_module}_{scenario.rc}_{temp}C.spef").touch()
    rcx = publish_response(workspace.directory, "rcx_ecc")
    _write_request(workspace.directory, step, {AnalysisData.PARASITICS: rcx})
    return step


def sta_step_with_request(workspace_dir, upstream, *, spefs=()):
    """An STA step whose req.json links *upstream* ({item: directory}) to published runs."""
    step = EccStep(name=StepEnum.STA.value, directory=workspace_dir / "sta_ecc")
    _write_request(
        workspace_dir,
        step,
        {
            item: publish_response(workspace_dir, directory, spefs=spefs)
            for item, directory in upstream.items()
        },
    )
    return step
