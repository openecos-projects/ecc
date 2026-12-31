"""Check RTL hierarchy handling at the synthesis and post-iDB netlist boundary."""

import io
import json
import re
import subprocess

import pytest

from chipcompiler.data import PDK, OriginDesign, Parameters, Workspace
from chipcompiler.tools.yosys import builder
from chipcompiler.tools.yosys.utility import check_slang_support, get_yosys_runtime

RTL = """
(* keep_hierarchy = "TRUE" *) module mod_kh(input a, output y);
  assign y = a;
endmodule
module BufferCC(input a, output y);
  assign y = a;
endmodule
(* blackbox = 0, keep_hierarchy = 1 *) module BlackZero(input a, output y);
  assign y = a;
endmodule
(* whitebox = 0, keep_hierarchy = 1 *) module WhiteZero(input a, output y);
  assign y = a;
endmodule
(* blackbox, keep_hierarchy = 1 *) module HardMacro(input a, output y);
endmodule
(* whitebox, keep_hierarchy = 1 *) module WhiteMacro(input a, output y);
  assign y = a;
endmodule
module top(input [5:0] a, output [5:0] y);
  wire b, c;
  mod_kh m (.a(a[0]), .y(y[0]));
  (* keep_hierarchy = "TRUE" *) BufferCC b1 (.a(a[1]), .y(b));
  (* keep_hierarchy = "TRUE" *) BufferCC b2 (.a(a[2]), .y(c));
  (* keep_hierarchy = 1 *) HardMacro hard_i (.a(b), .y(y[1]));
  (* keep_hierarchy = 1 *) WhiteMacro white_i (.a(c), .y(y[2]));
  BlackZero black_zero_i (.a(a[3]), .y(y[3]));
  WhiteZero white_zero_i (.a(a[4]), .y(y[4]));
  LibMacro lib_i (.A(a[5]), .Y(y[5]));
endmodule
"""


@pytest.mark.parametrize("suffix", [".v", ".sv"], ids=["native", "slang"])
@pytest.mark.parametrize("keep", [False, True], ids=["flat", "hierarchical"])
def test_synthesis_respects_hierarchy_policy(tmp_path, suffix, keep):
    command, env = get_yosys_runtime()
    if not command:
        pytest.skip("Yosys is not installed")
    env.pop("ECC_REPLAY_CAPTURE_DIR", None)
    env.pop("ECC_REPLAY_OFFSET_NS", None)
    if suffix == ".sv" and not check_slang_support(command, str(tmp_path), env, io.StringIO()):
        pytest.skip("Yosys slang frontend is not available")

    source = tmp_path / f"top{suffix}"
    source.write_text(RTL)
    liberty = tmp_path / "cells.lib"
    liberty.write_text(
        "library(test) { cell(LibMacro) { area : 10; pin(A) { direction : input; } "
        "pin(Y) { direction : output; } } }"
    )
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="top", top_module="top", origin_verilog=source),
        pdk=PDK(libs=[liberty]),
        parameters=Parameters(data={"frequency_max": 100}),
    )
    netlist = tmp_path / "synth.v"
    golden = tmp_path / "golden.v"
    step = builder.build_step(workspace, "synthesis", None, source, output_verilog=netlist)
    step.output.golden_verilog = golden
    builder.build_step_space(step)
    script_dir = builder.prepare_step_scripts(workspace, step)
    assert step.data.requires_slang == (suffix == ".sv")
    if keep:
        with (script_dir / "global_var.tcl").open("a") as config:
            # Yosys stat -top crashes on blackbox=0. Normalize only for reporting,
            # after synthesis and the golden netlist have preserved the hierarchy.
            config.write("""
set keep_hierarchy true
proc stat {args} {
    yosys attrmap -modattr -remove blackbox=0
    yosys stat {*}$args
}
""")

    result = subprocess.run(
        command + ["-Q", "-T", "-p", "tcl yosys_synthesis.tcl; write_json result.json"],
        cwd=script_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    modules = json.loads((script_dir / "result.json").read_text())["modules"]
    cells = modules["top"]["cells"]
    # Slang appends $top.<instance> to elaborated module names.
    rtl_cells = {
        "m": "mod_kh",
        "b1": "BufferCC",
        "b2": "BufferCC",
        "black_zero_i": "BlackZero",
        "white_zero_i": "WhiteZero",
    }
    expected = {"hard_i": "HardMacro", "white_i": "WhiteMacro", "lib_i": "LibMacro"}
    if keep:
        expected.update(rtl_cells)
    assert {name: cell["type"].partition("$")[0] for name, cell in cells.items()} == expected
    for instance in ("hard_i", "white_i"):
        assert int(modules[cells[instance]["type"]]["attributes"]["keep_hierarchy"], 2) == 1
    expected_modules = {"top", *rtl_cells.values()} if keep else {"top"}
    for path in (netlist, golden):
        names = re.findall(r"^module ([^\s(]+)", path.read_text(), re.MULTILINE)
        assert {name.lstrip("\\").partition("$")[0] for name in names} == expected_modules
    if not keep:
        assert {name.partition("$")[0] for name in modules}.isdisjoint(rtl_cells.values())
