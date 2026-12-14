import json
from pathlib import Path

import pytest

from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
from chipcompiler.data import SkippableStepEnum, StepEnum
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc_sizer import builder

from ._sizer_helpers import _sizer_runtime, _workspace


@pytest.mark.parametrize(
    "step_name,phase_dir",
    [
        (StepEnum.PREPLACE.value, "pre_CTS"),
        (SkippableStepEnum.TIMING_OPT.value, "post_CTS"),
    ],
)
@pytest.mark.parametrize("timing_format", ["generated", "structured", "legacy"])
def test_setup_and_hold_commands_share_typical_constraints_for_the_stage(
    tmp_path, monkeypatch, step_name, phase_dir, timing_format
):
    runtime = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime))
    workspace = _workspace(tmp_path)
    origin = workspace.directory / "origin"
    origin.mkdir(parents=True, exist_ok=True)
    workspace.pdk.sdc = None
    filename = "TYP_25_TYPICAL.tcl"
    if timing_format == "structured":
        source = origin / "user.sdc"
        source.write_text(SDC_INPUT_TEMPLATE)
        workspace.parameters.data.update(SdcInputs.from_file(source).parameters())
    elif timing_format == "legacy":
        workspace.pdk.sdc = origin / "user.sdc"
        workspace.pdk.sdc.write_text("create_clock -period 10 [get_ports clk]\n")
        filename = "user.sdc.ecc.tcl"
    workspace.pdk.name = "ics55"
    workspace.pdk.version = "v2"
    config = tool_config(
        Path(ecc_runner.__file__).parent / "configs", "sta_ecc.json", workspace.pdk
    )
    generate_timing_scripts(workspace)
    config_path = workspace.directory / "config" / "sta_ecc.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps(config))
    workspace.config[StepEnum.STA.value] = config_path
    workspace.pdk.libs = [Path(path) for path in config["liberty"][0]["path"]]
    step = builder.build_step(workspace, step_name, input_def=None, input_verilog=None)
    builder.build_step_space(step)
    if step_name == StepEnum.PREPLACE.value:
        assert step.script.sizer_hold_env is not None
        assert step.script.sizer_hold_cmd is not None
        step.script.sizer_hold_env.write_text("stale env\n")
        step.script.sizer_hold_cmd.write_text("stale command\n")
        assert step.script.dir is not None
        (step.script.dir / builder.SIZER_HOLD_RC_NAME).write_text("stale rc\n")
        monkeypatch.setattr(
            builder,
            "min_corner_libs",
            lambda _workspace: pytest.fail("preplace must not read STA Liberty"),
        )
    builder.build_step_config(workspace, step)

    assert step.script.sizer_cmd is not None
    assert step.script.sizer_hold_cmd is not None
    expected_sdc = f"-sdc {origin / phase_dir / filename}"
    assert [
        line for line in step.script.sizer_cmd.read_text().splitlines() if line.startswith("-sdc ")
    ] == [expected_sdc]
    if step_name == StepEnum.PREPLACE.value:
        assert not step.script.sizer_hold_cmd.exists()
        assert step.script.sizer_hold_env is not None
        assert not step.script.sizer_hold_env.exists()
        assert step.script.dir is not None
        assert not (step.script.dir / builder.SIZER_HOLD_RC_NAME).exists()
    else:
        assert step.script.sizer_hold_cmd.exists()
        assert [
            line
            for line in step.script.sizer_hold_cmd.read_text().splitlines()
            if line.startswith("-sdc ")
        ] == [expected_sdc]
