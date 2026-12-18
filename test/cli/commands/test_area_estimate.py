"""End-to-end measurements against the installed ICS55 9T library."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from chipcompiler.tools.yosys.utility import get_yosys_runtime
from test.pdk_runtime import complete_ics55_pdk_available

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
pytestmark = pytest.mark.pdk


@pytest.fixture(scope="module")
def pdk_root():
    # Capture the user's installation before the CLI tests isolate environment variables.
    return os.environ.get("ECC_PDK_ROOT", "")


@pytest.fixture(autouse=True)
def real_pdk(pdk_root, monkeypatch):
    if not complete_ics55_pdk_available(pdk_root, release="v2"):
        pytest.skip("ICS55 9T PDK unavailable")
    if pdk_root:
        monkeypatch.setenv("ECC_PDK_ROOT", pdk_root)


def _cli(*args):
    completed = subprocess.run(
        [sys.executable, "-m", "chipcompiler.cli.main", *args, "--json"],
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return json.loads(completed.stdout)


def _estimate(project, output, *options):
    if not get_yosys_runtime()[0]:
        pytest.skip("Yosys unavailable")
    result = _cli("area-estimate", "--project", project, "--output-dir", output, *options)
    assert {file.name: json.loads(file.read_text()) for file in output.iterdir()} == {
        "measurement.json": result,
        "provenance.json": result["provenance"],
        "resource_usage.json": result["resourceUsage"],
        "memory_inventory.json": result["inferredMemories"],
    }
    return result


def test_inspect_ics55():
    geometry = _cli("pdk", "inspect")
    for key in ("pdkDigest", "libraryDigest"):
        assert re.fullmatch("[0-9a-f]{64}", geometry.pop(key))
    assert geometry == {
        "siteWidthUm": 0.2,
        "siteHeightUm": 1.8,
        "tapDistanceUm": 58,
        "tapCellWidthUm": 1,
        "sideEndcapWidthUm": 1,
        "boundaryCapHeightUm": 1.8,
        "macroPlacementHaloUm": 3,
        "macroRoutingHaloUm": 3,
        "macroDieMarginUm": 2,
        "ioDieMarginUm": 140,
        "cornerWidthUm": 119.5,
        "signalPadWidthUm": 30,
        "nand2ReferenceMaster": "NAND2X1_9TSVT",
        "nand2ReferenceAreaUm2": 1.44,
        "routingLayers": ["MET2", "MET3", "MET4", "MET5"],
    }


def test_gcd_area(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path / "replay"))
    monkeypatch.setenv("YOSYS_SYNTH_STRATEGY", "AREA 2")
    result = _estimate(
        FIXTURES / "gcd", tmp_path / "measurement", "--clock", "clk", "--frequency-mhz", "100"
    )
    assert result["status"] == "complete"
    assert result["synthesisStrategy"] == "BALANCE 0"
    area = result["mappedStdCellAreaUm2"]
    assert area > 0 and result["gateEquivalentNand2"] == area / 1.44
    assert result["libertyLefReconciliationPct"] == 0
    assert sum(result["vtAreaBreakdown"].values()) == pytest.approx(area)
    assert result["timing"]["abcDelayPs"] > 0
    assert result["timing"]["staAvailable"] is False
    assert result["timing"]["verifiedFmaxMhz"] is None
    assert result["clocks"]["clockSinkCount"] > 0
    assert not (tmp_path / "replay").exists()


def test_mpc66_blink_area(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "design.v").write_bytes((FIXTURES / "mpc66_blink/mpc66_blink.v").read_bytes())
    (project / "ecc.toml").write_text(
        '[design]\ntop="mpc66_blink"\nrtl=["design.v"]\nclock_port="clock"\nfrequency_mhz=50\n'
    )
    result = _estimate(project, tmp_path / "output")
    assert result["status"] == "complete"
    assert result["ports"] == {
        "totalPortBits": 200,
        "portCount": 5,
        "inputBits": 68,
        "outputBits": 132,
        "inoutBits": 0,
    }
    assert result["clocks"]["declaredClocks"] == ["clock"]
    assert result["clocks"]["assumedFrequencyMhz"] == 50
    assert sorted(p.name for p in project.iterdir()) == ["design.v", "ecc.toml"]


def test_memory_stops_before_expansion(tmp_path):
    (tmp_path / "ram.v").write_text("""
module ram(input clk, we, input [11:0] addr, input [31:0] d, output [31:0] q);
  reg [31:0] mem [0:4095];
  always @(posedge clk) if (we) mem[addr] <= d;
  assign q = mem[addr];
endmodule
""")
    start = time.monotonic()
    result = _estimate(tmp_path, tmp_path / "output")
    assert time.monotonic() - start < 5
    assert result["status"] == "unmapped_memory"
    (memory,) = result["inferredMemories"]
    assert memory["bits"] == 131072
    assert memory["ffOnlyAreaLowerBoundUm2"]["min"] > 0
    assert result["warnings"] == ["LARGE_INFERRED_MEMORY", "LARGE_AGGREGATE_MEMORY"]


@pytest.mark.parametrize(
    ("suffix", "instance"),
    [
        ("v", "missing u(.a(a),.y(y))"),
        ("v", "missing u(a,y)"),
        ("v", "missing #(.P(3)) u(.a(a),.y(y))"),
        ("sv", "missing u(.a(a),.y(y))"),
    ],
)
def test_unresolved_blackbox(tmp_path, suffix, instance):
    (tmp_path / f"top.{suffix}").write_text(
        f"module top(input a,output y); {instance}; endmodule\n"
    )
    result = _estimate(tmp_path, tmp_path / "output", "--top", "top")
    assert result["status"] == "unresolved_blackbox"
    assert result["unresolvedInstances"] == [
        {"master": "missing", "category": "unknown_cell", "count": 1}
    ]
    assert not result["clocks"]["confirmedClockless"]


def test_clockless_area(tmp_path):
    (tmp_path / "logic.sv").write_text(
        "module logic_top(input logic a,b,output logic y); assign y=a^b; endmodule\n"
    )
    result = _estimate(tmp_path, tmp_path / "output", "--no-clock")
    assert result["status"] == "complete"
    assert result["clocks"]["confirmedClockless"]
    assert result["structureFeatures"]["netCount"] > 0
