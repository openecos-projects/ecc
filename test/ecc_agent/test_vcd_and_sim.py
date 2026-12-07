import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import PathGuard
from ecc_agent.tools import local_sim
from ecc_agent.tools.vcd import parse_vcd

VCD = """$timescale 10 ps $end
$scope module tb $end
$var wire 1 ! clk $end
$scope module dut $end
$var wire 2 # data [1:0] $end
$var real 1 * voltage $end
$var wire 2 # alias [1:0] $end
$upscope $end
$upscope $end
$enddefinitions $end
#0 $dumpvars
0!
b0z #
r1.5 *
$end
#4 1! bx1 #
$comment 1! b00 # $end
#8 0! b11 #
#10
"""


def test_vcd_timescale_filters_vectors_and_anomalies():
    result = parse_vcd(
        VCD,
        "dump.vcd",
        {
            "signals": ["clk", "tb.dut.data", "voltage"],
            "startTime": 4,
            "endTime": 9,
            "focusAnomalies": True,
            "maxSignals": 1,
            "maxTransitions": 1,
        },
    )
    assert result == {
        "source": "dump.vcd",
        "timescale": "10ps",
        "timeRange": {"start": 4, "end": 9},
        "totalSignals": 4,
        "truncated": True,
        "signals": [
            {
                "name": "tb.dut.data",
                "kind": "wire",
                "width": 2,
                "xCount": 1,
                "zCount": 0,
                "firstAnomalyTime": 4,
                "transitionCount": 2,
                "transitions": [{"time": 4, "value": "x1"}],
            }
        ],
        "anomalies": [{"signal": "tb.dut.data", "xCount": 1, "zCount": 0, "firstAnomalyTime": 4}],
    }
    full = parse_vcd(VCD, "dump.vcd", {})
    assert full["timeRange"] == {"start": 0, "end": 10}
    assert [row["transitions"][0]["value"] for row in full["signals"]] == ["0", "0z", "1.5", "0z"]
    assert [(row["xCount"], row["zCount"]) for row in full["anomalies"]] == [(1, 1), (1, 1)]


@pytest.mark.parametrize("text", ["", "unrecognized data", "$var wire 1 ! a $end"])
def test_malformed_vcd(text):
    with pytest.raises(ToolError, match="enddefinitions"):
        parse_vcd(text, "bad.vcd", {})


def test_empty_defined_waveform_and_invalid_window():
    assert parse_vcd("$enddefinitions $end", "empty.vcd", {}) == {
        "source": "empty.vcd",
        "timescale": None,
        "timeRange": {"start": 0, "end": 0},
        "totalSignals": 0,
        "signals": [],
        "anomalies": [],
        "truncated": False,
    }
    with pytest.raises(ToolError, match="endTime"):
        parse_vcd(VCD, "dump.vcd", {"startTime": 5, "endTime": 4})


@pytest.fixture
def rtl(tmp_path):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/dut.v").write_text("module dut; endmodule\n")
    (tmp_path / "rtl/tb.sv").write_text(
        'module tb; reg clk = 0; initial begin $dumpfile("custom.vcd"); '
        "$dumpvars(0,tb); #4 clk = 1; #4 $finish; end endmodule\n"
    )
    return PathGuard(tmp_path)


def test_local_sim_run_artifacts_and_latest_waveform(rtl, monkeypatch):
    monkeypatch.setattr(local_sim.shutil, "which", lambda name: "/bin/" + name)
    calls = []

    def run(argv, **options):
        calls.append((argv, options["timeout"]))
        if argv[0] == "/bin/vvp":
            (options["cwd"] / "custom.vcd").write_text(VCD)
            options["stdout"].write(b"simulation output")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(local_sim.subprocess, "run", run)
    result = local_sim.sim_run(rtl, {"testbench": "rtl/tb.sv", "topModule": "tb", "timeoutSec": 90})
    sim_id = result["simId"]
    directory = rtl.allowed_root / ".ecc-agent-sim" / sim_id
    assert calls[0] == (
        [
            "/bin/iverilog",
            "-g2012",
            "-o",
            str(directory / "sim.vvp"),
            "-s",
            "tb",
            str(rtl.allowed_root / "rtl/dut.v"),
            str(rtl.allowed_root / "rtl/tb.sv"),
        ],
        30,
    )
    assert calls[1][0] == ["/bin/vvp", str(directory / "sim.vvp")]
    assert 0 < calls[1][1] <= 30
    assert result["status"] == "passed"
    assert result["stdout"] == "simulation output"
    assert result["vcdPath"] == f".ecc-agent-sim/{sim_id}/dump.vcd"
    assert local_sim.sim_run(rtl, {"action": "list"})["runs"][0]["simId"] == sim_id
    assert local_sim.sim_run(rtl, {"action": "detail", "simId": sim_id})["logTail"].strip() == (
        "simulation output"
    )
    assert local_sim.waveform_inspect(rtl, {})["totalSignals"] == 4


@pytest.mark.parametrize(
    ("compile_result", "run_result", "status"),
    [
        (None, None, "timeout"),
        (1, None, "compile_error"),
        (0, 1, "runtime_error"),
        (0, None, "timeout"),
    ],
)
def test_simulation_records_failures(rtl, monkeypatch, compile_result, run_result, status):
    monkeypatch.setattr(local_sim.shutil, "which", lambda name: name)
    mocked = Mock(side_effect=[(compile_result, "", "error: stage"), (run_result, "", "")])
    monkeypatch.setattr(local_sim, "_command", mocked)
    result = local_sim.sim_run(rtl, {})
    assert result["status"] == status
    assert result["hasWaveform"] is False
    assert result["diagnostics"][0]["severity"] == "error"
    assert mocked.call_count == (2 if compile_result == 0 else 1)


def test_simulation_missing_tools_and_path_guards(rtl, monkeypatch):
    monkeypatch.setattr(local_sim.shutil, "which", lambda _: None)
    with pytest.raises(ToolError, match="iverilog and vvp"):
        local_sim.sim_run(rtl, {})
    monkeypatch.setattr(local_sim.shutil, "which", lambda name: name)
    command = Mock()
    monkeypatch.setattr(local_sim, "_command", command)
    with pytest.raises(ToolError, match="traversal"):
        local_sim.sim_run(rtl, {"testbench": "../tb.v"})
    with pytest.raises(ValueError, match="Invalid workspace ID"):
        local_sim.sim_run(rtl, {"action": "detail", "simId": "../run"})
    linked = rtl.allowed_root / "link.vcd"
    linked.symlink_to(Path(__file__))
    with pytest.raises(ValueError, match="Symbolic links"):
        local_sim.waveform_inspect(rtl, {"vcdPath": linked.name})
    command.assert_not_called()


@pytest.mark.skipif(
    not (shutil.which("iverilog") and shutil.which("vvp")), reason="Icarus unavailable"
)
def test_real_icarus_dump(rtl):
    result = local_sim.sim_run(rtl, {"testbench": "rtl/tb.sv", "topModule": "tb"})
    assert result["status"] == "passed", result
    assert local_sim.waveform_inspect(rtl, {"simId": result["simId"]})["signals"][0][
        "transitions"
    ] == [{"time": 0, "value": "0"}, {"time": 4, "value": "1"}]
