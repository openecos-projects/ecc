import gzip
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.replay.capture import capture_step
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from chipcompiler.tools.registry import get_tool_manifest
from chipcompiler.tools.yosys import builder, runner, utility
from chipcompiler.tools.yosys.adapter import YosysToolAdapter
from test.tools.managed import completed


@pytest.fixture
def probe(monkeypatch):
    probe = Mock(return_value=subprocess.CompletedProcess(["yosys"], 0, b"Yosys 0.70"))
    monkeypatch.setattr(utility, "probe", probe)
    return probe


@pytest.fixture
def synthesis(tmp_path, monkeypatch, probe):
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

    mock_runner = Mock(invoke=invoke)

    def run(managed=mock_runner):
        return adapter.run_workspace_step(
            workspace=workspace, step=step, ecc_module=None, runner=managed
        )

    return workspace, step, run


def test_worker_rejects_old_yosys_before_slang_or_synthesis(synthesis, probe):
    _, step, run = synthesis
    probe.return_value = subprocess.CompletedProcess(["yosys"], 0, b"Yosys 0.40")
    managed = Mock()
    report = run(managed)
    assert report.status == "failed"
    assert step.subflow.steps[0]["state"] == "Invalid"
    assert "Yosys 0.40 is older than required" in step.log.file.read_text()
    assert [call.args[0] for call in probe.call_args_list] == [["yosys", "-V"]]
    managed.invoke.assert_not_called()


@pytest.mark.parametrize("requires_slang", [True, False])
def test_worker_checks_slang_only_when_required(synthesis, probe, requires_slang):
    workspace, step, run = synthesis
    workspace.parameters.data["run_analysis"] = False
    step.data.requires_slang = requires_slang
    assert run().status == "ok"
    expected: list[tuple[str, str | None]] = [("-V", None)]
    if requires_slang:
        expected.append(("help read_slang", str(step.script.dir)))
    assert [(c.args[0][-1], c.kwargs.get("cwd")) for c in probe.call_args_list] == expected


def test_worker_reports_missing_slang_before_synthesis(synthesis, probe):
    _, step, run = synthesis
    step.data.requires_slang = True
    probe.side_effect = [
        probe.return_value,
        subprocess.CompletedProcess(["yosys"], 0, b"No such command: read_slang"),
        subprocess.CompletedProcess(["yosys"], 1, b"plugin unavailable\n"),
    ]
    managed = Mock()
    assert run(managed).status == "failed"
    assert step.subflow.steps[0]["state"] == "Invalid"
    assert "Neither builtin read_slang nor a loadable slang plugin" in step.log.file.read_text()
    managed.invoke.assert_not_called()


@pytest.fixture
def run_process(synthesis, monkeypatch):
    """Use the real managed runner with a child that emits valid staged netlists."""
    workspace, step, run = synthesis
    workspace.parameters.data["run_analysis"] = False
    netlists = (step.output.verilog, step.output.sim_verilog, step.output.golden_verilog)

    def launch(code, managed=None):
        program = """
import os
import sys
from pathlib import Path

for path in sys.argv[1:-1]:
    Path(path).write_text("module top(clk, y); endmodule")
"""
        command = [sys.executable, "-c", program + code, *(f"{p}.tmp" for p in netlists)]
        monkeypatch.setattr(utility, "get_yosys_runtime", lambda: (command, os.environ.copy()))
        report = run(managed)
        assert report.status == "ok"
        (invocation,) = report.invocations
        return invocation.stdout_log_path.read_bytes()

    return launch


def test_worker_keeps_slang_plugin_output_before_mirrored_stdout(synthesis, probe, run_process):
    _, step, _ = synthesis
    step.data.requires_slang = True
    probe.side_effect = [
        probe.return_value,
        subprocess.CompletedProcess(["yosys"], 0, b"No such command: read_slang"),
        subprocess.CompletedProcess(["yosys"], 0, b"loaded slang\n"),
    ]
    assert run_process("print('synthesis')") == b"synthesis\n"
    assert step.log.file.read_bytes() == b"loaded slang\nsynthesis\n"


@pytest.mark.parametrize("enabled", [True, False])
def test_worker_anchors_only_active_replay(run_process, monkeypatch, tmp_path, enabled):
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "stale")
    start = time.monotonic_ns() - 1_000_000
    monkeypatch.setenv("ECC_REPLAY_START_NS", str(start))
    if enabled:
        (tmp_path / "capture").mkdir()
        monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path / "capture"))
    else:
        monkeypatch.delenv("ECC_REPLAY_CAPTURE_DIR", raising=False)
    before = time.monotonic_ns() - start
    offset = run_process("print(os.getenv('ECC_REPLAY_OFFSET_NS'))").strip()
    if enabled:
        assert before <= int(offset) <= time.monotonic_ns() - start
    else:
        assert offset == b"None"


@pytest.mark.parametrize("output", [b"ab", b"abcdefghij"])
def test_worker_rerun_captures_full_mirrored_log(synthesis, run_process, output):
    workspace, step, _ = synthesis
    step.log.file.write_bytes(b"prior")
    with capture_step(workspace, step) as outcome:
        capture = Path(os.environ["ECC_REPLAY_CAPTURE_DIR"])
        stdout = run_process(f"sys.stdout.buffer.write({output!r})", ProcessManagedToolRunner())
        logical = capture / "logical"
        logical.mkdir()
        (logical / "0.json").write_text("{}")
        (logical / "0.event").write_text(json.dumps({"phase": "mapped", "elapsed_ns": 1}))
        outcome["ok"] = True

    assert stdout == step.log.file.read_bytes() == output
    attempt = capture.parent
    manifest = json.loads((attempt / "manifest.json").read_text())
    assert manifest["log_index"] == "logs/index.json"
    assert gzip.decompress((attempt / "logs/step.log.gz").read_bytes()) == output


def test_worker_runs_sta_without_injected_module(synthesis, monkeypatch, tmp_path):
    workspace, step, run = synthesis
    workspace.parameters.data.update(run_analysis=True, clock_port="clk")
    (tmp_path / "capture").mkdir()
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path / "capture"))
    monkeypatch.setenv("ECC_REPLAY_START_NS", str(time.monotonic_ns()))
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "0")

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


def test_worker_never_writes_workspace_aggregate_checklist(synthesis, probe, monkeypatch):
    from chipcompiler.data.checklist import workspace_checklist_path
    from chipcompiler.tools.ecc import signoff_checklist

    workspace, step, run = synthesis
    workspace.parameters.data["run_analysis"] = False
    home_checklist = workspace_checklist_path(workspace.directory)
    home_checklist.parent.mkdir(parents=True, exist_ok=True)
    sentinel = '{"sentinel": true}\n'
    home_checklist.write_text(sentinel)

    rebuild = Mock(wraps=signoff_checklist.rebuild_home_checklist)
    monkeypatch.setattr(signoff_checklist, "rebuild_home_checklist", rebuild)

    # 1) Normal run (Slang disabled) and 2) rerun (Slang enabled): step updates, home does not.
    for requires_slang in (False, True):
        step.data.requires_slang = requires_slang
        assert run().status == "ok"
        assert step.checklist.path.is_file()
        assert home_checklist.read_text() == sentinel
        rebuild.assert_not_called()

    # 3) Failed preflight (obsolete Yosys): still zero writes to home/checklist.json.
    probe.return_value = subprocess.CompletedProcess(["yosys"], 0, b"Yosys 0.40")
    assert run(Mock()).status == "failed"
    assert home_checklist.read_text() == sentinel
    rebuild.assert_not_called()

    # 4) Initial workspace setup via build_step_config still builds subflow + checklists once.
    home_checklist.unlink()
    builder.build_step_config(workspace, step)
    assert step.subflow.path.is_file()
    assert step.checklist.path.is_file()
    assert rebuild.call_count == 1
    assert home_checklist.is_file()
