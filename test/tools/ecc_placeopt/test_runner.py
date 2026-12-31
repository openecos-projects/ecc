"""Public worker entry points and integration with ECC's physical step services."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from chipcompiler.data.checklist import CheckState
from chipcompiler.data.step import StepMetrics
from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.runtime.protocol.termination import active_attempt_id
from chipcompiler.runtime.spi.tool import active_managed_runner
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc import signoff_checklist
from chipcompiler.tools.ecc.subflow import EccSubFlow
from chipcompiler.tools.ecc_placeopt import adapter, builder, runner
from chipcompiler.tools.ecc_placeopt.checklist import PlaceOptChecklist
from test.tools.ecc_placeopt._managed import gpu_failure, write_placement_outputs
from test.tools.managed import completed


def test_worker_uses_managed_runner_and_keeps_both_child_terminations(
    workspace, step, tool, db_engine, placement_runner, installed_binary, monkeypatch
):
    workspace.parameters.data.update({"place.gpu": 1, "run_analysis": True})
    build_cfg = Mock()
    build_metrics = Mock(return_value=StepMetrics())
    refresh_chk = Mock(return_value=True)
    monkeypatch.setattr(ecc_builder, "build_step_config", build_cfg)
    monkeypatch.setattr(ecc_metrics, "build_step_metrics", build_metrics)
    monkeypatch.setattr(signoff_checklist, "refresh_step_checklist", refresh_chk)
    factory = Mock(return_value=placement_runner)
    monkeypatch.setattr(adapter, "ProcessManagedToolRunner", factory)

    with active_attempt_id("worker"):
        report = tool.run_workspace_step(workspace=workspace, step=step)
    assert report.status == "ok"
    factory.assert_called_once_with(stdin_devnull=True, mirror_log_path=step.log.file)
    build_cfg.assert_called_once_with(workspace, step)
    assert [
        (t["attempt_id"], t["invocation_id"], t["raw_returncode"])
        for t in report.child_terminations
    ] == [("worker", "inv_01", 1), ("worker", "inv_01_cpu", 0)]
    assert [d["code"] for d in report.diagnostics] == ["tool.gpu_runtime_failed"]
    build_metrics.assert_called_once()
    assert build_metrics.call_args.kwargs["workspace"] is workspace
    assert build_metrics.call_args.kwargs["step"] is step
    assert isinstance(build_metrics.call_args.kwargs["subflow"], EccSubFlow)
    refresh_chk.assert_called_once_with(workspace, step)


def test_checklist_updates_existing_item_in_place(workspace, step, monkeypatch):
    monkeypatch.setattr(signoff_checklist, "refresh_step_checklist", Mock(return_value=True))
    checklist = PlaceOptChecklist(workspace, step)
    for state in (CheckState.WARNING, CheckState.PASS):
        checklist.update_item(step.name, "Legality", "Site overlap", state)
    assert checklist.save()
    (item,) = json.loads(step.checklist.path.read_text())["checklist"]
    assert (item["step"], item["state"], item["title"]) == ("placement", "pass", "Site overlap")


def test_macro_entry_uses_declared_layout_and_tcl(
    workspace, make_step, managed, installed_binary, db_engine
):
    step = make_step("macro_placement")
    workspace.parameters.data["run_analysis"] = False
    assert builder.step_shape(workspace, step.name, step_directory=step.directory) == (
        step.directory,
        step.output.def_,
        step.output.verilog,
    )

    def invoke(spec):
        write_placement_outputs(spec, {"completed": True, "terminal_stage": "macro_placement"})
        return completed(spec)

    managed.invoke.side_effect = invoke
    with active_managed_runner(managed):
        assert runner.run_macro_placement(workspace, step)
    argv = managed.invoke.call_args.args[0].argv
    assert argv[argv.index("--macro-tcl") + 1] == str(workspace.config["macro_location"])
    db_engine.feature_placement_map.assert_not_called()


@pytest.mark.parametrize(
    ("code", "timeout", "diagnostic"),
    [
        (-11, False, "tool.segfault"),
        (-9, True, "resource.step_timeout"),
        (0, False, "tool.protocol_violation"),
    ],
)
def test_direct_entry_surfaces_diagnostic_codes(
    workspace, step, installed_binary, managed, code, timeout, diagnostic
):
    managed.invoke.side_effect = lambda spec: replace(
        completed(spec, code), timed_out=timeout, tool_result_status="missing"
    )
    with (
        active_attempt_id("worker"),
        active_managed_runner(managed),
        pytest.raises(StepDiagnosticError) as exc,
    ):
        runner.run_step(workspace, step)
    assert exc.value.error.code == diagnostic
    assert not step.output.def_.exists()


def test_missing_binary_has_actionable_diagnostic(workspace, step, isolated_runtime):
    with pytest.raises(StepDiagnosticError, match="ECC_PLACEOPT_BINARY") as exc:
        runner.run_step(workspace, step)
    assert exc.value.error.code == "tool.not_available"


def test_invalid_telemetry_does_not_publish(workspace, step, installed_binary, managed, db_engine):
    def invoke(spec):
        (spec.cwd / "telemetry.json").write_text("{")
        return completed(spec)

    managed.invoke.side_effect = invoke
    with (
        active_managed_runner(managed),
        pytest.raises(StepDiagnosticError, match="Invalid PlaceOpt telemetry") as exc,
    ):
        runner.run_step(workspace, step)
    assert exc.value.error.code == "tool.protocol_violation"
    assert isinstance(ecc_runner.create_db_engine, Mock)
    ecc_runner.create_db_engine.assert_not_called()


def test_missing_reloaded_database_fails_step(
    workspace, step, installed_binary, managed, db_engine, placement_telemetry
):
    assert isinstance(ecc_runner.create_db_engine, Mock)
    assert isinstance(ecc_runner.save_data, Mock)
    ecc_runner.create_db_engine.return_value = None

    def invoke(spec):
        write_placement_outputs(spec, placement_telemetry)
        return completed(spec)

    managed.invoke.side_effect = invoke
    with active_managed_runner(managed):
        assert not runner.run_step(workspace, step)
    ecc_runner.save_data.assert_not_called()


@pytest.mark.parametrize(
    "line", ["CUDA initialization failed", "CUDA out of memory", "unknown error"]
)
def test_untrusted_log_alone_cannot_authorize_retry(tool, request_data, managed, line):
    def invoke(spec):
        report = gpu_failure(spec, observations=[])
        report.stderr_log_path.parent.mkdir(parents=True)
        report.stderr_log_path.write_text(line)
        return report

    managed.invoke.side_effect = invoke
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "failed"
    managed.invoke.assert_called_once()


def test_solver_output_is_preserved_after_failure(tool, request_data, managed):
    def invoke(spec):
        (spec.cwd / "out.def").write_bytes(b"partial")
        return gpu_failure(
            spec, solver_started=True, artifacts=[{"role": "def", "rel_path": "out.def"}]
        )

    managed.invoke.side_effect = invoke
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "failed"
    managed.invoke.assert_called_once()
    assert (request_data["staging_dir"] / "out.def").read_bytes() == b"partial"


def test_effective_stop_prevents_cpu_retry(tool, request_data, managed):
    managed.invoke.side_effect = lambda spec: replace(
        gpu_failure(spec), termination_record={"effective_stop_event_id": "stop1"}
    )
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "cancelled"
    managed.invoke.assert_called_once()
