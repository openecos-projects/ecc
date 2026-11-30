import inspect
import json
import os
from pathlib import Path
from typing import Any

import pytest
from rosettakit.errors import ValidationError

from chipcompiler.data import SkippableStepEnum, StepEnum

from ._sizer_helpers import _sizer_runtime, _workspace


def test_sizer_step_config_writes_env_and_cmd_files(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )

    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    with open(str(step.script.sizer_env), encoding="utf-8") as file:
        env_text = file.read()
    with open(str(step.script.sizer_cmd), encoding="utf-8") as file:
        cmd_text = file.read()

    assert "-num_vt 1" in env_text
    assert f"-tclFile {runtime_root / 'src' / 'sizer_os.tcl'}" in env_text
    assert "-lef tech.lef" in env_text
    assert "-lef std.lef" in env_text
    assert "-lib slow.lib" in env_text

    assert "-top gcd" in cmd_text
    assert "-useOpenSTA" in cmd_text
    assert "-def input.def" in cmd_text
    assert "-v input.v" in cmd_text
    assert f"-sdc {workspace.directory / 'origin/post_CTS/TYP_25_TYPICAL.tcl'}" in cmd_text
    assert "-asap7" not in cmd_text
    assert "-prft_only" not in cmd_text
    assert "-outputPath ." in cmd_text
    expected_def_out = str(sizer_builder.sizer_staging_def(step).resolve())
    expected_verilog_out = str(sizer_builder.sizer_staging_verilog(step).resolve())
    assert f"-def_out_path {expected_def_out}" in cmd_text
    assert f"-verilog_out_path {expected_verilog_out}" in cmd_text
    assert Path(expected_def_out).is_absolute()
    assert Path(expected_verilog_out).is_absolute()
    assert "-min_route_layer M2" in cmd_text
    assert "-max_route_layer M7" in cmd_text

    # No MIN corner declared: the hold-pass scripts stay absent.
    assert step.script.sizer_hold_env is not None
    assert step.script.sizer_hold_cmd is not None
    assert not step.script.sizer_hold_env.exists()
    assert not step.script.sizer_hold_cmd.exists()

    with open(str(step.subflow.path), encoding="utf-8") as file:
        subflow = json.load(file)
    assert [item["name"] for item in subflow["steps"]] == [
        "run sizer",
        "run legalization",
        "save data",
    ]

    with open(str(step.checklist.path), encoding="utf-8") as file:
        checklist = json.load(file)
    # Before Sizer runs, the design it hands on does not exist yet. The repair
    # contract is stated regardless: this step owns setup/hold repair, and with
    # no MIN corner declared the FF hold pass is surfaced as a warning.
    assert [(item["id"], item["state"]) for item in checklist["checklist"]] == [
        ("artifact.timing_optimization.def", "failed"),
        ("artifact.timing_optimization.verilog", "failed"),
        ("quality.timing_opt.repair_owner", "pass"),
        ("quality.timing_opt.hold_repair", "warning"),
    ]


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


@pytest.mark.parametrize("version, with_hold", [("v1", True), ("v2", True), ("v2", False)])
def test_sizer_setup_rc_from_merged_ics55_config(tmp_path, monkeypatch, version, with_hold):
    from chipcompiler.data.workspace.tool_configs import tool_config
    from chipcompiler.tools.ecc_sizer import builder

    workspace, step = _setup_rc_step(tmp_path, monkeypatch)
    workspace.pdk.version = version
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
    if version == "v1":
        assert config["setup_stage"] == {"global_routing_rc": {}}
        assert not rc_file.exists()
        assert "-setRCFile" not in env
        return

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


@pytest.mark.parametrize(
    "step_name, rc_mode",
    [(SkippableStepEnum.TIMING_OPT.value, "1"), (StepEnum.PREPLACE.value, "0")],
)
def test_sizer_step_config_writes_ff_hold_pass_only_for_timing_optimization(
    tmp_path, monkeypatch, step_name, rc_mode
):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))

    workspace = _workspace(tmp_path)
    min_lib = tmp_path / "ff_rcbest.lib"
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": [str(tmp_path / "ss.lib")]},
                    {"corner": "MIN", "path": [str(min_lib)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    setup_cmd_text = step.script.sizer_cmd.read_text(encoding="utf-8")
    setup_use_gr_rc = next(
        line for line in setup_cmd_text.splitlines() if line.startswith("-use_gr_rc ")
    )
    assert setup_use_gr_rc == f"-use_gr_rc {rc_mode}"
    hold_env = step.script.sizer_hold_env
    hold_cmd = step.script.sizer_hold_cmd
    assert hold_env is not None and hold_cmd is not None
    if step_name == StepEnum.PREPLACE.value:
        assert not hold_env.exists()
        assert not hold_cmd.exists()
        return

    assert sizer_builder.min_corner_libs(workspace) == [min_lib]
    assert hold_env.is_file()
    assert hold_cmd.is_file()
    hold_env_text = hold_env.read_text(encoding="utf-8")
    assert "-lib slow.lib" in hold_env_text
    assert f"-minlib {min_lib}" in hold_env_text
    hold_cmd_text = hold_cmd.read_text(encoding="utf-8")
    assert {
        "setup": setup_use_gr_rc,
        "hold": next(line for line in hold_cmd_text.splitlines() if line.startswith("-use_gr_rc ")),
    } == {"setup": f"-use_gr_rc {rc_mode}", "hold": "-use_gr_rc 0"}
    assert "-hold_only" in hold_cmd_text
    assert "-hold_margin 0.1" in hold_cmd_text
    assert ("-dp_padding 1" in hold_cmd_text) is (step_name == SkippableStepEnum.TIMING_OPT.value)
    assert "-spef " not in hold_cmd_text
    assert f"-def {sizer_builder.sizer_setup_staging_def(step)}" in hold_cmd_text
    assert f"-def_out_path {sizer_builder.sizer_staging_def(step).resolve()}" in hold_cmd_text
    assert (
        f"-verilog_out_path {sizer_builder.sizer_staging_verilog(step).resolve()}" in hold_cmd_text
    )


def test_sizer_hold_pass_reads_hold_margin_from_ecc_config(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))

    workspace = _workspace(tmp_path)
    min_lib = tmp_path / "ff_rcbest.lib"
    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MIN", "path": [str(min_lib)]}]}),
        encoding="utf-8",
    )
    workspace.config["sizer"] = tmp_path / "sizer_ecc.json"
    workspace.config["sizer"].write_text(json.dumps({"hold_margin": 0.25}), encoding="utf-8")

    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    assert step.script.sizer_hold_cmd is not None
    hold_cmd_text = step.script.sizer_hold_cmd.read_text(encoding="utf-8")
    assert "-hold_margin 0.25" in hold_cmd_text


def test_sizer_hold_pass_rejects_negative_hold_margin(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))

    workspace = _workspace(tmp_path)
    workspace.config["sizer"] = tmp_path / "sizer_ecc.json"
    workspace.config["sizer"].write_text(json.dumps({"hold_margin": -0.1}), encoding="utf-8")
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)

    with pytest.raises(ValueError, match="hold_margin must be non-negative"):
        sizer_builder.build_hold_config(workspace, step, [Path("ff.lib")])


def test_min_corner_libs_reads_sta_contract_verbatim(tmp_path):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    workspace = _workspace(tmp_path)
    assert sizer_builder.min_corner_libs(workspace) == []

    workspace.config[StepEnum.STA.value] = tmp_path / "sta_ecc.json"
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": ["ss.lib"]},
                    {"corner": "MIN", "path": ["ff.lib", "/abs/ff2.lib"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    # Liberty paths pass through untouched; workspace configuration owns
    # anchoring them under the PDK root.
    assert sizer_builder.min_corner_libs(workspace) == [Path("ff.lib"), Path("/abs/ff2.lib")]


def test_sizer_metrics_write_qor_files_from_db_summary(tmp_path):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder
    from chipcompiler.tools.ecc_sizer import metrics as sizer_metrics

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    sizer_builder.build_sub_flow(workspace, step)
    assert step.feature.db is not None
    step.feature.db.write_text(
        json.dumps(
            {
                "Design Layout": {
                    "die_area": 1200.5,
                    "die_bounding_width": 40,
                    "die_bounding_height": 30,
                    "die_usage": 0.4,
                    "core_area": 900.25,
                    "core_usage": 0.5,
                },
                "Design Statis": {
                    "num_iopins": 12,
                    "num_instances": 100,
                    "num_nets": 80,
                },
            }
        ),
        encoding="utf-8",
    )

    metrics = sizer_metrics.build_step_metrics(workspace, step)

    assert metrics is not None
    assert step.analysis.qor_metrics is not None
    assert step.analysis.qor_metrics.is_file()
    assert step.analysis.qor_summary is not None
    assert step.analysis.qor_summary.is_file()
    payload = json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))
    assert payload["step"] == SkippableStepEnum.TIMING_OPT.value
    assert any(record.get("id") == "die_area" for record in payload["metrics"])
    with open(str(step.subflow.path), encoding="utf-8") as file:
        subflow = json.load(file)
    assert [item["name"] for item in subflow["steps"]] == [
        "run sizer",
        "run legalization",
        "save data",
    ]


def test_sizer_config_preserves_runtime_parseable_order(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    runtime_root = _sizer_runtime(tmp_path)
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(runtime_root))

    workspace = _workspace(tmp_path)
    workspace.pdk.tech = tmp_path / "tech_lef" / "tech.lef"
    workspace.pdk.lefs = [tmp_path / "lef_dir" / "std_cell.lef"]
    workspace.pdk.libs = [tmp_path / "lib_dir" / "slow_corner.lib"]
    timing_input = tmp_path / "constraints" / "main_clock.sdc"
    timing_input.parent.mkdir()
    timing_input.write_text("create_clock -period 10 [get_ports clk]\n")
    workspace.pdk.sdc = timing_input
    workspace.pdk.spef = tmp_path / "rcx" / "route_parasitic.spef"

    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=tmp_path / "inputs" / "input_def.def",
        input_verilog=tmp_path / "inputs" / "input_rtl.v",
    )

    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    with open(str(step.script.sizer_env), encoding="utf-8") as file:
        env_lines = file.read().splitlines()
    with open(str(step.script.sizer_cmd), encoding="utf-8") as file:
        cmd_lines = [line for line in file.read().splitlines() if line]

    assert env_lines[0] == "-num_vt 1"
    assert f"-lef {workspace.pdk.tech}" in env_lines
    assert f"-lef {workspace.pdk.lefs[0]}" in env_lines
    assert f"-lib {workspace.pdk.libs[0]}" in env_lines
    assert f"-tclFile {runtime_root / 'src' / 'sizer_os.tcl'}" in env_lines

    expected_def_out = str(sizer_builder.sizer_staging_def(step).resolve())
    expected_verilog_out = str(sizer_builder.sizer_staging_verilog(step).resolve())
    assert cmd_lines == [
        "-useOpenSTA",
        "-use_gr_rc 1",
        "-top gcd",
        f"-def {step.input.def_}",
        f"-v {step.input.verilog}",
        f"-sdc {workspace.directory / 'origin/post_CTS/main_clock.sdc.ecc.tcl'}",
        "-outputPath .",
        f"-def_out_path {expected_def_out}",
        f"-verilog_out_path {expected_verilog_out}",
        "-min_route_layer M2",
        "-max_route_layer M7",
    ]


def test_sizer_cmd_omits_missing_input_paths(tmp_path):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=None,
        input_verilog=None,
    )

    cmd_text = sizer_builder._cmd_text(workspace, step)

    assert "-def None" not in cmd_text
    assert "-v None" not in cmd_text
    assert "-def " not in cmd_text
    assert "-v " not in cmd_text


def test_sizer_config_rejects_whitespace_paths_unsupported_by_runtime(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=tmp_path / "inputs" / "input def.def",
        input_verilog=Path("input.v"),
    )

    sizer_builder.build_step_space(step)
    with pytest.raises(ValidationError, match=r"unquoted-value-needs-quoting"):
        sizer_builder.build_step_config(workspace, step)


def test_sizer_builder_uses_rosettakit_options_without_raw_workaround():
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    source = inspect.getsource(sizer_builder)

    assert "_sizer_value" not in source
    assert "_sizer_option" not in source
    assert "_sizer_options" not in source
    assert "raw_line" not in source
    assert "allow_unsafe_raw" not in source


def test_sizer_config_omits_empty_optional_paths(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))

    workspace = _workspace(tmp_path)
    workspace.pdk.sdc = None
    workspace.pdk.spef = None
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path(""),
        input_verilog=Path(""),
    )

    sizer_builder.build_step_space(step)
    sizer_builder.build_step_config(workspace, step)

    with open(str(step.script.sizer_cmd), encoding="utf-8") as file:
        cmd_lines = file.read().splitlines()

    assert "-def " not in cmd_lines
    assert "-v " not in cmd_lines
    assert "-sdc " not in cmd_lines
    assert "-spef " not in cmd_lines


def test_sizer_step_declares_db_geometry_and_keeps_standard_dirs(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_DB_BACKEND", raising=False)
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )

    assert step.output.db == step.directory / "output" / "design.edb"
    assert step.output.image == step.directory / "output" / "thumbnail.png"
    assert step.output.geometry_manifest is None
    assert step.name == SkippableStepEnum.TIMING_OPT.value
    assert step.directory.name == "timing_optimization_sizer"
    assert isinstance(step.directory, Path)
    assert " " not in os.path.basename(str(step.output.verilog))
    assert os.path.basename(str(step.output.def_)) == "gcd_timing_optimization.def.gz"
    assert os.path.basename(str(step.output.verilog)) == "gcd_timing_optimization.v.gz"

    sizer_builder.build_step_space(step)

    for path in (
        step.output.dir,
        step.data.dir,
        step.feature.dir,
        step.report.dir,
        step.log.dir,
        step.script.dir,
        step.analysis.dir,
    ):
        assert path and os.path.isdir(path)
        assert isinstance(path, Path)


def test_sizer_step_keeps_caller_input_paths(tmp_path):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    workspace = _workspace(tmp_path)
    input_def = Path(f"{workspace.directory}/timing_optimization_sizer_inputs/input.def")
    input_verilog = Path(f"{workspace.directory}/timing_optimization_sizer_inputs/input.v")
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=input_def,
        input_verilog=input_verilog,
    )

    assert step.input.def_ == Path(input_def)
    assert step.input.verilog == Path(input_verilog)
    assert str(step.input.def_) == str(input_def)
    assert str(step.input.verilog) == str(input_verilog)


def test_sizer_step_keeps_caller_output_paths_that_share_old_prefix(tmp_path):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    workspace = _workspace(tmp_path)
    output_def = Path(f"{workspace.directory}/timing_optimization_sizer_outputs/output.def")
    output_verilog = Path(f"{workspace.directory}/timing_optimization_sizer_outputs/output.v")
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
        output_def=output_def,
        output_verilog=output_verilog,
    )

    assert step.output.def_ == Path(output_def)
    assert step.output.verilog == Path(output_verilog)
    assert str(step.output.def_) == str(output_def)
    assert str(step.output.verilog) == str(output_verilog)


def test_sizer_command_resolves_from_env_root_before_path(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer.utility import get_sizer_command

    env_root = tmp_path / "ecc-sizer"
    (env_root / "bin").mkdir(parents=True)
    env_sizer = env_root / "bin" / "Sizer"
    env_sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    env_sizer.chmod(0o755)

    path_dir = tmp_path / "on-path"
    path_dir.mkdir()
    path_sizer = path_dir / "Sizer"
    path_sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    path_sizer.chmod(0o755)

    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(env_root))

    assert get_sizer_command() == [str(env_sizer)]

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(tmp_path / "absent"))
    assert get_sizer_command() == [str(path_sizer)]

    monkeypatch.delenv("CHIPCOMPILER_ECC_SIZER_ROOT", raising=False)
    assert get_sizer_command() == [str(path_sizer)]


def test_sizer_command_skips_non_executable_env_override(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer.utility import get_sizer_command

    env_root = tmp_path / "ecc-sizer"
    (env_root / "bin").mkdir(parents=True)
    env_sizer = env_root / "bin" / "Sizer"
    env_sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    env_sizer.chmod(0o644)

    path_dir = tmp_path / "on-path"
    path_dir.mkdir()
    path_sizer = path_dir / "Sizer"
    path_sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    path_sizer.chmod(0o755)

    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(env_root))

    assert get_sizer_command() == [str(path_sizer)]


def test_sizer_command_resolves_from_path_only(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer.utility import get_sizer_command, is_eda_exist

    monkeypatch.delenv("CHIPCOMPILER_ECC_SIZER_ROOT", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sizer = bin_dir / "Sizer"
    sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    sizer.chmod(0o755)

    monkeypatch.setenv("PATH", str(bin_dir))

    assert get_sizer_command() == [str(sizer)]
    assert is_eda_exist() is True

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")

    assert get_sizer_command() == [str(sizer)]
    assert is_eda_exist() is True

    sizer.unlink()
    sizer_lower = bin_dir / "sizer"
    sizer_lower.write_text("#!/bin/sh\n", encoding="utf-8")
    sizer_lower.chmod(0o755)

    assert get_sizer_command() == []
    assert is_eda_exist() is False

    empty_path = tmp_path / "empty"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    assert get_sizer_command() == []
    assert is_eda_exist() is False


def test_sizer_runtime_root_resolves_from_path_binary(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer.utility import find_sizer_root, get_sizer_root

    monkeypatch.delenv("CHIPCOMPILER_ECC_SIZER_ROOT", raising=False)
    runtime_root = _sizer_runtime(tmp_path)
    built_sizer = runtime_root / "build" / "src" / "Sizer"
    built_sizer.parent.mkdir(parents=True)
    built_sizer.write_text("#!/bin/sh\n", encoding="utf-8")
    built_sizer.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "Sizer").symlink_to(built_sizer)
    monkeypatch.setenv("PATH", str(bin_dir))

    assert find_sizer_root() == runtime_root.resolve()
    assert get_sizer_root() == runtime_root.resolve()


def test_sizer_runtime_root_is_absent_without_env_or_discoverable_runtime(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import utility as sizer_utility

    monkeypatch.delenv("CHIPCOMPILER_ECC_SIZER_ROOT", raising=False)

    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    assert sizer_utility.find_sizer_root() is None
    assert sizer_utility.get_sizer_root() is None
    assert sizer_utility.is_sizer_runtime_exist() is False


def test_sizer_build_step_config_rewrites_legacy_one_stage_subflow(tmp_path, monkeypatch):
    from chipcompiler.tools.ecc_sizer import builder as sizer_builder

    monkeypatch.setenv("CHIPCOMPILER_ECC_SIZER_ROOT", str(_sizer_runtime(tmp_path)))
    workspace = _workspace(tmp_path)
    step: Any = sizer_builder.build_step(
        workspace=workspace,
        step_name=SkippableStepEnum.TIMING_OPT.value,
        input_def=Path("input.def"),
        input_verilog=Path("input.v"),
    )
    sizer_builder.build_step_space(step)
    assert step.subflow.path is not None
    step.subflow.path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "path": str(step.subflow.path),
                "steps": [
                    {
                        "name": "run sizer",
                        "state": "Success",
                        "runtime": "",
                        "peak memory (mb)": 0,
                        "info": {},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    sizer_builder.build_step_config(workspace, step)

    with open(str(step.subflow.path), encoding="utf-8") as file:
        subflow = json.load(file)
    assert [item["name"] for item in subflow["steps"]] == [
        "run sizer",
        "run legalization",
        "save data",
    ]
    assert {item["state"] for item in subflow["steps"]} == {"Unstart"}
