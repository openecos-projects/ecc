"""Replay export must preserve synthesis state, including traversal order."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from chipcompiler.tools.yosys import builder
from chipcompiler.tools.yosys.utility import get_yosys_runtime


@pytest.mark.parametrize("capture_error", [False, True])
def test_logical_capture_preserves_order_and_mapped_netlist(tmp_path, capture_error):
    command, env = get_yosys_runtime()
    if not command:
        pytest.skip("Yosys is not installed")
    env.pop("ECC_REPLAY_CAPTURE_DIR", None)
    env.pop("ECC_REPLAY_OFFSET_NS", None)
    source = tmp_path / "top.v"
    source.write_text(
        "module top(input [7:0] a,b,input c,output [7:0] y);\nassign y=c?(a-b):(a+b); endmodule\n"
    )
    helper = Path(builder.__file__).parent / "scripts" / "replay.tcl"
    outputs = []
    for enabled in (False, True):
        run = tmp_path / str(enabled)
        run.mkdir()
        capture = run / "capture"
        if capture_error and enabled:
            (capture / "logical" / "000000.json").mkdir(parents=True)
        script = run / "run.tcl"
        script.write_text(
            f"yosys -import\nsource {{{helper}}}\n"
            f"yosys read_verilog {{{source}}}\n"
            "yosys synth -top top -run :fine\n"
            + (f"set ::env(ECC_REPLAY_CAPTURE_DIR) {{{capture}}}\n" if enabled else "")
            + "set replay_start_us [expr {[clock microseconds] + 60000000}]\n"
            + "replay_logical generic_synthesis\n"
            # A sorted design can still be logically equivalent while changing
            # later technology mapping. Assert iteration order before ABC too.
            "yosys tee -o order.txt select -list */c:*\n"
            "yosys abc -g AND,OR,XOR,XNOR,MUX\n"
            "yosys write_json final.json\n"
        )
        result = subprocess.run(
            command + ["-Q", "-T", "-c", str(script)],
            cwd=run,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        outputs.append(
            ((run / "order.txt").read_text(), json.loads((run / "final.json").read_text()))
        )
        if enabled:
            if capture_error:
                assert json.loads((capture / "error.json").read_text()) == {
                    "error": "logical capture failed"
                }
            else:
                snapshot = json.loads((capture / "logical" / "000000.json").read_text())
                assert snapshot["modules"]["top"]["cells"]
                assert (
                    json.loads((capture / "logical" / "000000.event").read_text())["elapsed_ns"]
                    == 0
                )
        else:
            assert not capture.exists()
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("offset", ["", "invalid", "1000000000"])
def test_logical_capture_publishes_complete_samples_with_safe_phase(tmp_path, monkeypatch, offset):
    tclsh = shutil.which("tclsh")
    if tclsh is None:
        pytest.skip("tclsh unavailable")
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", offset)
    monkeypatch.setenv(
        "YOSYS_REPLAY_SCRIPT", str(Path(builder.__file__).parent / "scripts/replay.tcl")
    )
    script = tmp_path / "test.tcl"
    script.write_text(
        r"""
source $::env(YOSYS_REPLAY_SCRIPT)
proc yosys {command args} {
  if {$command eq "write_json"} {
    set path [lindex $args 0]
    if {![string match *.json.tmp $path]} { error "Expected temporary path" }
    set stream [open $path w]
    puts $stream {{"modules":{}}}
    close $stream
  }
}
replay_logical {a"b\c}
rename yosys ""
replay_logical failed
""",
        encoding="utf-8",
    )
    subprocess.run([tclsh, str(script)], check=True, capture_output=True, text=True)

    event = json.loads((tmp_path / "logical/000000.event").read_text())
    assert event["phase"] == "a_b_c"
    assert event["elapsed_ns"] >= (int(offset) if offset.isdecimal() else 0)
    assert json.loads((tmp_path / "logical/000000.json").read_text()) == {"modules": {}}
    assert json.loads((tmp_path / "error.json").read_text()) == {"error": "logical capture failed"}
    assert not list(tmp_path.rglob("*.tmp"))


def test_logical_capture_skips_when_disable_env_is_set(tmp_path, monkeypatch):
    tclsh = shutil.which("tclsh")
    if tclsh is None:
        pytest.skip("tclsh unavailable")
    monkeypatch.setenv("ECC_DISABLE_REPLAY", "1")
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv(
        "YOSYS_REPLAY_SCRIPT", str(Path(builder.__file__).parent / "scripts/replay.tcl")
    )
    script = tmp_path / "disabled.tcl"
    script.write_text(
        r"""
source $::env(YOSYS_REPLAY_SCRIPT)
proc yosys {command args} {
  error "yosys must not be called when ECC_DISABLE_REPLAY=1"
}
replay_logical generic_synthesis
""",
        encoding="utf-8",
    )
    subprocess.run([tclsh, str(script)], check=True, capture_output=True, text=True)
    assert not (tmp_path / "logical").exists()
    assert not (tmp_path / "error.json").exists()
