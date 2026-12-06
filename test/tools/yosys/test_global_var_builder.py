import json
import os
import re
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from chipcompiler.data import (
    PDK,
    OriginDesign,
    Parameters,
    StepEnum,
    StepInput,
    Workspace,
    YosysData,
    YosysFeature,
    YosysOutput,
    YosysReport,
    YosysStep,
)
from chipcompiler.data.pdk import get_pdk
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.yosys import builder as yosys_builder
from chipcompiler.tools.yosys.subflow import YosysSubFlow


def _write_file(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _build_workspace_and_step(tmp_path, *, rtl_name="top.v", create_rtl=True, filelist=None):
    rtl_file = tmp_path / rtl_name
    if create_rtl:
        _write_file(rtl_file, "module top; endmodule\n")

    lib_a = _write_file(tmp_path / "lib" / "std cell.lib")
    lib_b = _write_file(tmp_path / "lib" / "fast.lib")
    extra_lib = _write_file(tmp_path / "lib" / "extra corner.lib")
    db_config = _write_file(
        tmp_path / "config" / "db.json",
        json.dumps({"INPUT": {"lib_path": [str(extra_lib)]}}),
    )

    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(
            name="top",
            top_module="top",
            origin_verilog=rtl_file,
            input_filelist=filelist,
        ),
        pdk=PDK(
            libs=[lib_a, lib_b],
            dont_use=["DFF*", "CELL WITH SPACE"],
            tie_low_cell="TIELO",
            tie_high_cell="TIEHI",
            abc_driver_cell="BUFX4",
            abc_load=0.02,
        ),
        parameters=Parameters(data={"frequency_max": 100}),
        config={"db": db_config},
    )

    step = YosysStep(
        name="synthesis",
        directory=tmp_path / "synthesis_yosys",
        input=StepInput(verilog=rtl_file),
        output=YosysOutput(
            verilog=tmp_path / "synthesis_yosys" / "output" / "top.v.gz",
            sim_verilog=tmp_path / "synthesis_yosys" / "output" / "top_sim.v.gz",
        ),
        data=YosysData(dir=tmp_path / "synthesis_yosys" / "data"),
        feature=YosysFeature(stat=tmp_path / "synthesis_yosys" / "feature" / "stat.json"),
        report=YosysReport(
            stat=tmp_path / "synthesis_yosys" / "report" / "stat.json",
            check=tmp_path / "synthesis_yosys" / "report" / "check.rpt",
        ),
    )
    return workspace, step, rtl_file


def test_yosys_builder_constructs_path_objects_and_creates_dirs(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="top", top_module="top"),
    )
    rtl_file = tmp_path / "top.v"

    step = yosys_builder.build_step(
        workspace=workspace,
        step_name=StepEnum.SYNTHESIS.value,
        input_def=None,
        input_verilog=rtl_file,
    )

    expected_step_dir = tmp_path / f"{StepEnum.SYNTHESIS.value}_yosys"
    assert step.directory == expected_step_dir
    assert isinstance(step.directory, Path)
    assert step.input.verilog == rtl_file
    assert step.output.dir == expected_step_dir / "output"
    assert step.script.main == expected_step_dir / "script" / "synthesis_main.tcl"

    yosys_builder.build_step_space(step)

    assert step.output.dir and step.output.dir.is_dir()
    assert step.data.tmp and step.data.tmp.is_dir()
    assert step.script.dir and step.script.dir.is_dir()
    assert step.analysis.dir and step.analysis.dir.is_dir()


def test_yosys_subflow_writes_path_payload_as_json_strings(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="top", top_module="top"),
    )
    step = yosys_builder.build_step(
        workspace=workspace,
        step_name=StepEnum.SYNTHESIS.value,
        input_def=None,
        input_verilog=tmp_path / "top.v",
    )
    yosys_builder.build_step_space(step)

    YosysSubFlow(workspace, step)

    with open(str(step.subflow.path), encoding="utf-8") as file:
        data = json.load(file)
    assert data["path"] == str(step.subflow.path)


def test_plain_verilog_filelist_uses_native_parser(tmp_path):
    filelist = _write_file(tmp_path / "sources.f", "top.v\n")
    workspace, step, _ = _build_workspace_and_step(tmp_path, filelist=filelist)

    text = yosys_builder.generate_global_var_tcl(workspace, step)

    assert "set use_slang false" in text
    assert "set filelist" not in text
    assert "set rtl_file [list " in text
    assert os.path.abspath(tmp_path / "top.v") in text
    assert step.data.requires_slang is False


def test_systemverilog_filelist_keeps_slang_mode(tmp_path):
    source = _write_file(tmp_path / "top.sv", "module top; endmodule\n")
    filelist = _write_file(tmp_path / "sources.f", f"{source}\n")
    workspace, step, _ = _build_workspace_and_step(tmp_path, filelist=filelist)

    text = yosys_builder.generate_global_var_tcl(workspace, step)

    assert "set use_slang true" in text
    assert re.search(rf"^set\s+filelist\s+{re.escape(os.path.abspath(filelist))}$", text, re.M)
    assert "set rtl_file" not in text
    assert step.data.requires_slang is True


def test_rtl_mode_emits_rtl_file_as_tcl_list(tmp_path):
    workspace, step, rtl_file = _build_workspace_and_step(tmp_path)

    text = yosys_builder.generate_global_var_tcl(workspace, step)

    assert "set rtl_file [list " in text
    assert os.path.abspath(rtl_file) in text
    assert "set use_slang false" in text
    assert step.data.requires_slang is False


def test_lists_are_emitted_as_tcl_lists_without_split(tmp_path):
    workspace, step, _ = _build_workspace_and_step(tmp_path)

    text = yosys_builder.generate_global_var_tcl(workspace, step)

    assert "set dont_use_cells [list " in text
    assert "set lib_stdcell_list [list " in text
    assert "set lib_list [list " in text
    assert "[split" not in text
    assert "set clk_period_ps [expr {1000000.0 / $clk_freq_mhz}]" in text


@pytest.mark.parametrize(("release", "hvt_marker"), [("v1", "_H7CH_"), ("v2", "_9THVT_")])
@pytest.mark.parametrize("library_source", ["pdk", "db", "both"])
def test_hvt_is_excluded_from_synthesis_but_preserved_for_backend(
    tmp_path, minimal_ics55_pdk_factory, library_source, release, hvt_marker
):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    pdk_root = minimal_ics55_pdk_factory(tmp_path / "pdk", release=release)
    workspace.pdk = get_pdk("ics55", pdk_root=pdk_root)
    workspace.pdk.libs = [path for path in workspace.pdk.libs if hvt_marker not in path.name]
    baseline = yosys_builder.generate_global_var_tcl(workspace, step)

    configs_dir = Path(yosys_builder.__file__).resolve().parents[1] / "ecc/configs"
    sta = tool_config(configs_dir, "sta_ecc.json", workspace.pdk)
    hvt_libs = [
        _write_file(pdk_root / path.lstrip("/"))
        for corner in sta["liberty"]
        for path in corner["path"]
        if hvt_marker in Path(path).name
    ]
    assert hvt_libs
    if library_source in ("pdk", "both"):
        workspace.pdk.libs.extend(hvt_libs)
    db_path = Path(workspace.config["db"])
    db = json.loads(db_path.read_text())
    if library_source in ("db", "both"):
        db["INPUT"]["lib_path"].extend(str(path) for path in hvt_libs)
        db_path.write_text(json.dumps(db))
    backend_pdk = deepcopy(workspace.pdk)

    text = yosys_builder.generate_global_var_tcl(workspace, step)

    assert [line for line in text.splitlines() if line.startswith("set lib")] == [
        line for line in baseline.splitlines() if line.startswith("set lib")
    ]
    assert workspace.pdk == backend_pdk
    assert json.loads(db_path.read_text()) == db


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("missing_top", "TOP_NAME"),
        ("missing_frequency", "CLK_FREQ_MHZ"),
        ("zero_frequency", "positive number"),
        ("invalid_frequency", "positive number"),
        ("missing_inputs", "Neither RTL_FILE"),
    ],
)
def test_validation_errors_are_preserved(tmp_path, case, message):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    if case == "missing_top":
        workspace.design.top_module = ""
    elif case == "missing_frequency":
        workspace.parameters.data.pop("frequency_max")
    elif case == "zero_frequency":
        workspace.parameters.data["frequency_max"] = 0
    elif case == "invalid_frequency":
        workspace.parameters.data["frequency_max"] = "fast"
    elif case == "missing_inputs":
        step.input.verilog = tmp_path / "missing.v"

    with pytest.raises(ValueError, match=message):
        yosys_builder.generate_global_var_tcl(workspace, step)


def test_paths_with_spaces_remain_single_tcl_list_element(tmp_path):
    if shutil.which("tclsh") is None:
        pytest.skip("tclsh is not available")

    workspace, step, rtl_file = _build_workspace_and_step(
        tmp_path,
        rtl_name="rtl input.v",
    )

    text = yosys_builder.generate_global_var_tcl(workspace, step)
    result = subprocess.run(
        ["tclsh"],
        input=text + "\nputs [llength $rtl_file]\nputs [lindex $rtl_file 0]\n",
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout.splitlines()[-2:] == ["1", os.path.abspath(rtl_file)]


def test_liberty_args_keep_paths_with_spaces_as_single_arguments(tmp_path):
    if shutil.which("tclsh") is None:
        pytest.skip("tclsh is not available")

    workspace, step, _ = _build_workspace_and_step(tmp_path)
    init_tech = Path(yosys_builder.__file__).resolve().parent / "scripts" / "init_tech.tcl"

    text = yosys_builder.generate_global_var_tcl(workspace, step)
    result = subprocess.run(
        ["tclsh"],
        input=(
            text
            + "\nproc yosys args {}\n"
            + f"source {{{init_tech}}}\n"
            + 'foreach arg $liberty_args {puts "LIB:$arg"}\n'
            + 'foreach arg $tech_cells_args {puts "STD:$arg"}\n'
        ),
        text=True,
        capture_output=True,
        check=True,
    )

    lib_args = [
        line.removeprefix("LIB:") for line in result.stdout.splitlines() if line.startswith("LIB:")
    ]
    stdcell_args = [
        line.removeprefix("STD:") for line in result.stdout.splitlines() if line.startswith("STD:")
    ]

    assert lib_args == [
        "-liberty",
        os.path.abspath(tmp_path / "lib" / "std cell.lib"),
        "-liberty",
        os.path.abspath(tmp_path / "lib" / "fast.lib"),
        "-liberty",
        os.path.abspath(tmp_path / "lib" / "extra corner.lib"),
    ]
    assert stdcell_args == [
        "-liberty",
        os.path.abspath(tmp_path / "lib" / "std cell.lib"),
        "-liberty",
        os.path.abspath(tmp_path / "lib" / "fast.lib"),
    ]


def test_slang_extra_args_emits_list_and_validates_entries(tmp_path):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    workspace.parameters = Parameters(data={"frequency_max": 100})
    baseline = yosys_builder.generate_global_var_tcl(workspace, step)
    assert "set slang_extra_args [list ]" in baseline

    workspace.parameters = Parameters(
        data={
            "frequency_max": 100,
            "synthesis": {"slang_args": ["--allow-hierarchical-const", "-DFOO=1"]},
        }
    )
    configured = yosys_builder.generate_global_var_tcl(workspace, step)
    assert "--allow-hierarchical-const" in configured
    assert "-DFOO=1" in configured


@pytest.mark.parametrize(
    "bad_slang_args",
    [
        "--allow-hierarchical-const",
        [""],
        ["   "],
        ["--ok\n--bad"],
        ["--top"],
        ["--top=other"],
        ["-f"],
        ["-Fother.f"],
        ["-C"],
        ["-Cextra.f"],
        ["--cmd-file"],
        ["--cmd-file=extra.f"],
    ],
)
def test_slang_extra_args_rejects_invalid_or_reserved_entries(tmp_path, bad_slang_args):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    workspace.parameters = Parameters(
        data={"frequency_max": 100, "synthesis": {"slang_args": bad_slang_args}}
    )

    with pytest.raises(ValueError):
        yosys_builder.generate_global_var_tcl(workspace, step)


@pytest.mark.parametrize(
    ("params", "expected_freq"),
    [
        ({"_flow": {"no_clock": True}, "clock": "", "frequency_max": 0}, "100"),
        ({"_flow": {"no_clock": True}, "clock": "", "frequency_max": 0.0}, "100"),
        ({"_flow": {"no_clock": True}}, "100"),
        ({"_flow": {"no_clock": True}, "clock": "   ", "frequency_max": 250}, "250"),
        ({"clock": "", "frequency_max": 0}, "100"),
    ],
)
def test_clockless_synthesis_allows_zero_and_missing_frequency(tmp_path, params, expected_freq):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    workspace.parameters = Parameters(data=params)

    content = yosys_builder.generate_global_var_tcl(workspace, step)

    assert "set no_clock true" in content
    assert f"set clk_freq_mhz {expected_freq}" in content
    assert "expr {1000000.0 / $clk_freq_mhz}" in content


@pytest.mark.parametrize(
    "params",
    [
        {"_flow": {"no_clock": True}, "clock": "", "frequency_max": -5},
        {"_flow": {"no_clock": True}, "clock": "", "frequency_max": False},
        {"_flow": {"no_clock": True}, "clock": "", "frequency_max": True},
        {"_flow": {"no_clock": True}, "clock": "", "frequency_max": float("nan")},
        {"_flow": {"no_clock": True}, "clock": "", "frequency_max": float("inf")},
        {"_flow": {"no_clock": True}, "clock": "clk", "frequency_max": 0},
        {
            "_flow": {"no_clock": True},
            "clock": "",
            "frequency_max": 0,
            "sdc": {"primary_clocks": "create_clock -name core -period 10 [get_ports clk]"},
        },
        {"_flow": {"no_clock": False}, "clock": "", "frequency_max": 0},
    ],
)
def test_clockless_synthesis_validates_invalid_frequency_and_retained_clock(tmp_path, params):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    workspace.parameters = Parameters(data=params)

    with pytest.raises(ValueError, match="CLK_FREQ_MHZ must be positive number"):
        yosys_builder.generate_global_var_tcl(workspace, step)


def test_clockless_synthesis_respects_external_user_sdc_and_validates_flag(tmp_path):
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    user_sdc = _write_file(tmp_path / "user.sdc", "create_clock -period 10 [get_ports clk]\n")
    workspace.pdk.sdc = user_sdc
    workspace.parameters = Parameters(
        data={"_flow": {"no_clock": True}, "clock": "", "frequency_max": 0}
    )

    with pytest.raises(ValueError, match="CLK_FREQ_MHZ must be positive number"):
        yosys_builder.generate_global_var_tcl(workspace, step)

    workspace.pdk.sdc = None
    workspace.parameters = Parameters(data={"_flow": {"no_clock": "yes"}, "frequency_max": 100})

    with pytest.raises(ValueError, match="no_clock must be a boolean"):
        yosys_builder.generate_global_var_tcl(workspace, step)


def test_synthesis_strategy_defaults_overrides_and_env_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("YOSYS_SYNTH_STRATEGY", raising=False)
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    workspace.parameters = Parameters(data={"frequency_max": 100})
    default_tcl = yosys_builder.generate_global_var_tcl(workspace, step)
    assert (
        "set synth_strategy {DELAY 4}" in default_tcl
        or 'set synth_strategy "DELAY 4"' in default_tcl
    )

    monkeypatch.setenv("YOSYS_SYNTH_STRATEGY", "AREA 0")
    env_tcl = yosys_builder.generate_global_var_tcl(workspace, step)
    assert "AREA 0" in env_tcl

    workspace.parameters = Parameters(
        data={"frequency_max": 100, "synthesis": {"strategy": "BALANCE 3"}}
    )
    param_tcl = yosys_builder.generate_global_var_tcl(workspace, step)
    assert "BALANCE 3" in param_tcl
    assert "AREA 0" not in param_tcl


@pytest.mark.parametrize(
    "bad_strategy",
    ["", "   ", "SPEED 0", "DELAY 99", "AREA -1", "AREA", 42],
)
def test_synthesis_strategy_rejects_invalid_values(tmp_path, monkeypatch, bad_strategy):
    monkeypatch.delenv("YOSYS_SYNTH_STRATEGY", raising=False)
    workspace, step, _ = _build_workspace_and_step(tmp_path)
    workspace.parameters = Parameters(
        data={"frequency_max": 100, "synthesis": {"strategy": bad_strategy}}
    )

    with pytest.raises(ValueError, match="synthesis.strategy"):
        yosys_builder.generate_global_var_tcl(workspace, step)
