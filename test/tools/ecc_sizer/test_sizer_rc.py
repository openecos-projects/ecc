import json
from pathlib import Path
from typing import Any

import pytest

from chipcompiler.data import SkippableStepEnum, StepEnum

from ._sizer_helpers import _sizer_runtime, _workspace


def test_sizer_config_emits_configured_placement_wire_rc(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))

    workspace = _workspace(tmp_path)
    workspace.config["sizer"] = tmp_path / "sizer_ecc.json"
    workspace.config["sizer"].write_text(
        json.dumps(
            {
                "hold_stage": {
                    "hold_margin": 0.02,
                    "placement_wire_rc_corner": "MIN_m40/Cbest",
                    "placement_wire_resistance_ohm_per_um": 1.053236741,
                    "placement_wire_capacitance_pf_per_um": 0.0002207,
                },
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    hold_cmd = step.script.sizer_hold_cmd.read_text(encoding="utf-8")
    expected = {
        "-placement_wire_rc_corner MIN_m40/Cbest",
        "-placement_wire_resistance_ohm_per_um 1.053236741",
        "-placement_wire_capacitance_pf_per_um 0.0002207",
    }
    assert expected <= set(hold_cmd.splitlines())


def test_sizer_config_rejects_partial_placement_wire_rc(tmp_path):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    workspace = _workspace(tmp_path)
    workspace.config["sizer"] = tmp_path / "sizer_ecc.json"
    workspace.config["sizer"].write_text(
        json.dumps({"hold_stage": {"placement_wire_resistance_ohm_per_um": 1.0}}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )

    with pytest.raises(ValueError, match="must be configured together"):
        sizer_builder._hold_cmd_text(workspace, step)


def _setup_rc_step(tmp_path, monkeypatch, step_name=SkippableStepEnum.TIMING_OPT.value):
    from chipcompiler.tools.ecc_sizer import builder

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))
    workspace = _workspace(tmp_path)
    workspace.config["sizer"] = tmp_path / "sizer_ecc.json"
    step = builder.build_step(workspace, step_name, Path("input.def"), Path("input.v"))
    builder.build_step_space(step)
    return workspace, step


@pytest.mark.parametrize("with_hold", [True, False])
def test_sizer_setup_rc_from_merged_ics55_config(tmp_path, monkeypatch, with_hold):
    from chipcompiler.data.workspace.tool_configs import tool_config
    from chipcompiler.tools.ecc_sizer import builder

    workspace, step = _setup_rc_step(tmp_path, monkeypatch)
    config = tool_config(Path(builder.__file__).parent / "configs", "sizer_ecc.json", workspace.pdk)
    workspace.config["sizer"].write_text(json.dumps(config))
    if with_hold:
        workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
        workspace.config[StepEnum.STA.value].write_text(
            json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]})
        )
    builder.build_step_config(workspace, step)

    rc_file = builder.sizer_setup_rc(step)
    assert step.script.dir is not None
    assert step.script.sizer_env is not None
    assert rc_file == step.script.dir / "setup.rc_file"
    env = step.script.sizer_env.read_text()
    if with_hold:
        assert step.script.sizer_hold_env is not None
        hold_rc = builder.sizer_hold_rc(step)
        assert f"-setRCFile {hold_rc.resolve()}\n" in step.script.sizer_hold_env.read_text()
        assert "set_layer_rc -corner min -layer MET1 " in hold_rc.read_text()
    assert env.endswith(f"-setRCFile {rc_file.resolve()}\n")
    assert rc_file.read_text() == (
        "# source corner: MAX_125/Cworst\n"
        "set_layer_rc -layer MET1 -resistance 0.001421317 -capacitance 0.00024463\n"
        "set_layer_rc -layer MET2 -resistance 0.000969408 -capacitance 0.00023107\n"
        "set_layer_rc -layer MET3 -resistance 0.000969408 -capacitance 0.00023041\n"
        "set_layer_rc -layer MET4 -resistance 0.000969408 -capacitance 0.00023029\n"
        "set_layer_rc -layer MET5 -resistance 0.000969408 -capacitance 0.00025276\n"
        "set_layer_rc -via CT -resistance 0.03\n"
        "set_layer_rc -via VIA1 -resistance 0.002\n"
        "set_layer_rc -via VIA2 -resistance 0.002\n"
        "set_layer_rc -via VIA3 -resistance 0.002\n"
        "set_layer_rc -via VIA4 -resistance 0.002\n"
    )


@pytest.mark.parametrize(
    "step_name, config",
    [
        (SkippableStepEnum.TIMING_OPT.value, {"setup_stage": {"global_routing_rc": {}}}),
        (SkippableStepEnum.TIMING_OPT.value, {"global_routing_rc": {"corner": "legacy"}}),
        (StepEnum.PREPLACE.value, {"setup_stage": "ignored"}),
    ],
)
def test_sizer_clears_unused_setup_rc(tmp_path, monkeypatch, step_name, config):
    from chipcompiler.tools.ecc_sizer import builder

    workspace, step = _setup_rc_step(tmp_path, monkeypatch, step_name)
    workspace.config["sizer"].write_text(json.dumps(config))
    rc_file = builder.sizer_setup_rc(step)
    rc_file.write_text("stale\n")
    assert step.script.sizer_env is not None
    step.script.sizer_env.write_text(f"-setRCFile {rc_file.resolve()}\n")

    builder.build_step_config(workspace, step)

    assert not rc_file.exists()
    assert "-setRCFile" not in step.script.sizer_env.read_text()


@pytest.mark.parametrize(
    "setup_stage, error",
    [
        ([], "setup_stage must be an object"),
        ({"global_routing_rc": None}, "setup_stage global_routing_rc must be an object"),
        ({"global_routing_rc": {"corner": "  "}}, "requires corner"),
        ({"global_routing_rc": {"corner": "MAX"}}, "layers must not be empty"),
        ({"global_routing_rc": {"corner": "MAX", "layers": {"M1": {}}}}, "invalid RC values"),
    ],
)
def test_sizer_rejects_invalid_setup_rc(tmp_path, monkeypatch, setup_stage, error):
    from chipcompiler.tools.ecc_sizer import builder

    workspace, step = _setup_rc_step(tmp_path, monkeypatch)
    workspace.config["sizer"].write_text(json.dumps({"setup_stage": setup_stage}))

    with pytest.raises(ValueError, match=error):
        builder.build_step_config(workspace, step)


def test_sizer_config_emits_global_routing_layer_rc_file(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))
    workspace = _workspace(tmp_path)
    workspace.config["sizer"] = tmp_path / "sizer_ecc.json"
    workspace.config["sizer"].write_text(
        json.dumps(
            {
                "hold_stage": {
                    "hold_margin": 0.02,
                    "rc_mode": "global_routing",
                    "global_routing_rc": {
                        "corner": "MIN_m40/Cbest",
                        "layers": {
                            "MET2": {
                                "resistance_ohm_per_um": 1.053236741,
                                "capacitance_pf_per_um": 0.0002207,
                            }
                        },
                        "vias": {"VIA1": {"resistance_ohm": 2.0}},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": ["ff.lib"]}]}),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    hold_cmd = step.script.sizer_hold_cmd.read_text(encoding="utf-8")
    hold_env = step.script.sizer_hold_env.read_text(encoding="utf-8")
    rc_file = sizer_builder.sizer_hold_rc(step)
    assert "-use_gr_rc 1" in hold_cmd
    assert f"-setRCFile {rc_file.resolve()}" in hold_env
    assert "-lib slow.lib" in hold_env
    assert "-minlib ff.lib" in hold_env
    assert "placement_wire_resistance" not in hold_cmd
    assert rc_file.read_text(encoding="utf-8") == (
        "# source corner: MIN_m40/Cbest\n"
        "set_layer_rc -corner min -layer MET2 -resistance 0.001053236741 -capacitance 0.0002207\n"
        "set_layer_rc -corner min -via VIA1 -resistance 0.002\n"
    )
