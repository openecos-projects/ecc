import json
import logging
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.tools.registry import get_tool_manifest
from chipcompiler.tools.yosys import builder, runner, utility
from chipcompiler.tools.yosys.adapter import YosysToolAdapter
from test.tools.managed import completed


@pytest.fixture
def synthesis(tmp_path, monkeypatch):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="top", top_module="top"))
    step = builder.build_step(workspace, "synthesis", None, tmp_path / "top.v")
    builder.build_step_space(step)
    monkeypatch.setattr(builder, "generate_global_var_tcl", lambda *_: "")
    monkeypatch.setattr(utility, "get_yosys_runtime", lambda: (["yosys"], {}))
    manifest = get_tool_manifest("yosys")
    assert manifest is not None
    adapter = YosysToolAdapter(manifest)

    def invoke(spec):
        for path in (step.output.verilog, step.output.sim_verilog, step.output.golden_verilog):
            Path(f"{path}.tmp").write_text("module top(clk, y); endmodule\n")
        assert step.feature.stat
        step.feature.stat.write_text(json.dumps({"design": {"num_cells": 3}}))
        report = completed(spec)
        report.termination_record["termination_id"] = "yosys_main"
        return report

    def run():
        return adapter.run_workspace_step(
            workspace=workspace, step=step, ecc_module=None, runner=Mock(invoke=invoke)
        )

    return workspace, step, run


def test_worker_runs_sta_without_injected_module(synthesis, monkeypatch, tmp_path):
    workspace, step, run = synthesis
    workspace.parameters.data.update(run_analysis=True, clock_port="clk")
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path / "capture"))

    def sta(*, workspace, step, ecc_module):
        assert "ECC_REPLAY_CAPTURE_DIR" not in os.environ
        return True

    analyze = Mock(side_effect=sta)
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", analyze)
    assert run().status == "ok"
    analyze.assert_called_once_with(workspace=workspace, step=step, ecc_module=None)
    assert os.environ["ECC_REPLAY_CAPTURE_DIR"] == str(tmp_path / "capture")
    assert json.loads(step.checklist.path.read_text())["status"] == "ready"
    assert json.loads(step.analysis.qor_metrics.read_text())["metrics"][0]["value"] == 3
    assert [(stage["name"], stage["state"]) for stage in step.subflow.steps] == [
        ("run yosys", "Success"),
        ("analysis", "Success"),
    ]


@pytest.mark.parametrize(
    ("parameters", "reason"),
    [
        ({"run_analysis": False, "clock_port": "clk"}, "flow.run_analysis is disabled"),
        ({"_flow": {"no_clock": True}, "clock_port": ""}, "the design has no clock"),
    ],
)
def test_worker_skips_sta_but_finishes_analysis(synthesis, monkeypatch, caplog, parameters, reason):
    workspace, step, run = synthesis
    workspace.parameters.data.update(parameters)
    corner = step.feature.dir / "post_synthesis"
    corner.mkdir()
    stale = [corner / "timing_paths.json", corner / "power_summary.json"]
    for path in stale:
        path.write_text("{}")
    analyze = Mock()
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", analyze)
    with caplog.at_level(logging.INFO, logger=runner.__name__):
        assert run().status == "ok"
    analyze.assert_not_called()
    assert reason in caplog.text
    assert not any(path.exists() for path in stale)
    assert step.analysis.qor_metrics.is_file()
    assert step.checklist.path.is_file()


def test_worker_rejects_missing_clock_before_sta(synthesis, monkeypatch, caplog):
    workspace, step, run = synthesis
    workspace.parameters.data["sdc"] = {
        "primary_clocks": "create_clock -name clk -period 10 [get_ports clock_x]"
    }
    analyze = Mock()
    monkeypatch.setattr(runner, "_run_ecc_synthesis_sta", analyze)
    report = run()
    assert report.status == "failed"
    assert [invocation.invocation_id for invocation in report.invocations] == ["yosys_main"]
    analyze.assert_not_called()
    assert step.subflow.steps[0]["state"] == "Invalid"
    assert "clock target 'clock_x'" in caplog.text
    assert "ERROR: clock target 'clock_x'" in step.log.file.read_text()
