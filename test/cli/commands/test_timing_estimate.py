"""Exercise the public measurement contract with the real ICS55 9T tools."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from chipcompiler.tools.yosys.utility import get_yosys_runtime
from test.pdk_runtime import complete_ics55_pdk_available

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
pytestmark = pytest.mark.pdk


@pytest.fixture(scope="module")
def installed_pdk():
    return os.environ.get("ECC_PDK_ROOT", "")


@pytest.fixture
def estimate(installed_pdk, monkeypatch, tmp_path):
    if not complete_ics55_pdk_available(installed_pdk, release="v2"):
        pytest.skip("ICS55 9T PDK unavailable")
    if not get_yosys_runtime()[0] or not importlib.util.find_spec("ecc_tools_bin"):
        pytest.skip("Yosys or ECC Tools unavailable")
    if installed_pdk:
        monkeypatch.setenv("ECC_PDK_ROOT", installed_pdk)
    replay = tmp_path / "replay"
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(replay))
    output = tmp_path / "output"

    def invoke(project, *options):
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "chipcompiler.cli.main",
                "timing-estimate",
                "--project",
                project,
                "--output-dir",
                output,
                "--json",
                *options,
            ],
            text=True,
            capture_output=True,
            timeout=90,
            check=False,
        )
        assert run.returncode == 0, run.stdout + run.stderr
        result = json.loads(run.stdout)
        area = result["areaMeasurement"]
        assert {p.name: json.loads(p.read_text()) for p in output.iterdir()} == {
            "timing_measurement.json": result,
            "provenance.json": result["provenance"],
            "resource_usage.json": result["resourceUsage"],
            "memory_inventory.json": area["inferredMemories"],
        }
        assert result["schemaVersion"] == "ecc-timing-measurement-v1"
        assert area["schemaVersion"] == "ecc-area-measurement-v1"
        for key in ("profileId", "synthesisStrategy", "inputDigest", "topModule"):
            assert area[key] == result[key]
        assert result["provenance"] == {
            **area["provenance"],
            "sdcDigest": result["sdcSummary"]["sdcDigest"],
        }
        assert not replay.exists()
        return result

    return invoke


def test_gcd_infers_clock_and_measures_area_and_timing(estimate):
    result = estimate(FIXTURES / "gcd", "--top-paths", "3")
    assert result["status"] == "complete"
    assert result["sdcSource"] == "auto_inferred"
    assert result["sdcSummary"]["clockPort"] == "clk"
    assert result["synthesisStrategy"] == "DELAY 1"
    assert result["areaMeasurement"]["mappedStdCellAreaUm2"] > 0
    sta = result["postSynthSta"]
    assert sta["verifiedSignoffFmaxMhz"] is None
    assert sta["postSynthFmaxMhz"] == round(1000 / (10 - sta["setupWnsNs"]), 2)
    paths = result["criticalPaths"]
    assert [p["rank"] for p in paths] == [1, 2, 3]
    assert paths[0]["slackNs"] == pytest.approx(sta["setupWnsNs"], abs=0.001)
    assert paths[0]["topCells"] and paths[0]["cellDelayNs"] > 0
    assert paths[0]["netDelayNs"] == 0
    assert paths[0]["pathGroup"] in {g["group"] for g in sta["pathGroups"]}


def test_optimized_blink(estimate):
    result = estimate(
        FIXTURES / "mpc66_blink",
        "--profile",
        "timing-opt-v1",
        "--clock",
        "clock",
        "--frequency-mhz",
        "50",
    )
    assert result["status"] == "complete"
    assert result["synthesisStrategy"] == "DELAY 4"
    assert result["sdcSource"] == "generated_from_args"
    assert result["postSynthSta"]["clockPeriodNs"] == 20


def test_user_sdc_takes_priority(estimate, tmp_path):
    sdc = tmp_path / "tight.sdc"
    sdc.write_text("create_clock -name core -period 0.5 [get_ports clk]\n")
    result = estimate(FIXTURES / "gcd", "--sdc", sdc, "--frequency-mhz", "25")
    assert result["status"] == "complete"
    assert result["sdcSource"] == "user_sdc"
    assert result["sdcSummary"] == {
        "clockPort": "clk",
        "isVirtualClock": False,
        "clockPeriodNs": 0.5,
        "targetFrequencyMhz": 2000,
        "sdcDigest": hashlib.sha256(sdc.read_bytes()).hexdigest(),
    }
    assert result["postSynthSta"]["setupWnsNs"] < 0


def test_virtual_clock(estimate, tmp_path):
    (tmp_path / "logic.v").write_text(
        "module logic_top(input a,b,output y); assign y=a^b; endmodule\n"
    )
    result = estimate(tmp_path, "--no-clock")
    assert result["status"] == "complete"
    assert result["sdcSummary"]["isVirtualClock"]
    assert result["criticalPaths"][0]["pathGroup"] == "in2out"
    assert result["criticalPaths"][0]["requiredNs"] == 10


@pytest.mark.parametrize(
    ("status", "rtl"),
    [
        (
            "unmapped_memory",
            """
module ram(input clk, we, input [11:0] addr, input [31:0] d, output [31:0] q);
  reg [31:0] mem [0:4095];
  always @(posedge clk) if (we) mem[addr] <= d;
  assign q = mem[addr];
endmodule
""",
        ),
        ("unresolved_blackbox", "module top(input a,output y); missing u(a,y); endmodule\n"),
    ],
)
def test_incomplete_mapping_keeps_diagnostics(estimate, tmp_path, status, rtl):
    (tmp_path / "top.v").write_text(rtl)
    result = estimate(tmp_path)
    area = result["areaMeasurement"]
    assert result["status"] == area["status"] == status
    assert (result["postSynthSta"], result["criticalPaths"]) == (None, [])
    if status == "unmapped_memory":
        assert area["inferredMemories"][0]["bits"] == 131072
    else:
        assert area["unresolvedInstances"] == [
            {"master": "missing", "category": "unknown_cell", "count": 1}
        ]
