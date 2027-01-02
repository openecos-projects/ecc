"""PlaceOpt owns run and publication stages only for physical steps it executes."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from chipcompiler.data.artifacts.geometry import CLOCK_TREE_FILENAMES, native_clock_tree
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.runtime.protocol.termination import active_attempt_id
from chipcompiler.runtime.spi.tool import active_managed_runner
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.subflow import EccSubFlow, EccSubFlowEnum
from chipcompiler.tools.ecc_placeopt import adapter, artifacts
from chipcompiler.tools.geometry import validate_manifest
from test.geometry_fixture import write_manifest
from test.tools.ecc_placeopt._managed import gpu_failure, result_report


def _stages(step):
    return {s["name"]: s for s in json.loads(step.subflow.path.read_text())["steps"]}


@pytest.mark.parametrize(
    ("name", "stage", "telemetry"),
    [
        (StepEnum.PLACEMENT, "run placement", {}),
        (StepEnum.CTS, "run CTS", {"terminal_stage": "post_cts", "invoked_icts": True}),
        (StepEnum.ROUTING, "run routing", {"terminal_stage": "detailed_route"}),
    ],
)
@pytest.mark.parametrize("run_analysis", [False, True])
def test_successful_subflow(
    workspace,
    make_step,
    tool,
    placement_runner,
    placement_telemetry,
    db_engine,
    installed_binary,
    name,
    stage,
    telemetry,
    run_analysis,
):
    step = make_step(name.value)
    workspace.parameters.data.update({"run_analysis": run_analysis, "place.gpu": 1})
    workspace._runtime_flow_observer = Mock()
    placement_telemetry.update(telemetry)
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        report = adapter.execute_workspace_step(tool, workspace, step, None)

    assert report.status == "ok"
    stages = _stages(step)
    expected = ["load data", stage, "save data"]
    if run_analysis:
        expected.append("analysis")
    else:
        assert stages["analysis"]["state"] == StateEnum.Unstart
    for key in expected:
        assert stages[key]["state"] == StateEnum.Success
        assert stages[key]["runtime"]
    spec = placement_runner.invoke.call_args.args[0]
    assert stages[stage]["info"] == {
        "backend": "cpu",
        "sta_backend": spec.argv[spec.argv.index("--sta-backend") + 1],
    }
    events = workspace._runtime_flow_observer.on_subflow_stage.call_args_list
    assert [c.args[1]["name"] for c in events if c.args[1]["state"] == StateEnum.Ongoing] == [
        stage,
        "save data",
    ]
    assert not spec.cwd.parent.exists()


def test_macro_keeps_ecc_subflow(
    workspace, make_step, tool, placement_runner, placement_telemetry, db_engine, installed_binary
):
    step = make_step(StepEnum.MACRO_PLACEMENT.value)
    workspace.parameters.data.update({"run_analysis": True, "place.gpu": 0})
    placement_telemetry["terminal_stage"] = "macro_placement"
    flow = EccSubFlow(workspace, step)
    flow.update_step(EccSubFlowEnum.load_data.value, StateEnum.Success, info={"owner": "ecc"})
    before = step.subflow.path.read_bytes()
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        assert adapter.execute_workspace_step(tool, workspace, step, None).status == "ok"
    assert step.subflow.path.read_bytes() == before
    assert step.analysis.qor_metrics.is_file()


def test_unconfigured_subflow(workspace, step, tool, placement_runner, db_engine, installed_binary):
    step.subflow.path = None
    workspace.parameters.data.update({"run_analysis": False, "place.gpu": 0})
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        assert adapter.execute_workspace_step(tool, workspace, step, None).status == "ok"
    assert step.subflow.steps == []


@pytest.mark.parametrize("status", ["failed", "crashed", "timed_out", "violated", "exception"])
def test_failed_retry_cleans_both_attempts(
    workspace, step, tool, managed, installed_binary, status
):
    workspace.parameters.data["place.gpu"] = 1
    # Without a worker attempt, v2 stores both tool results under the scratch root.
    manifest = installed_binary.parents[1] / "share/ecc-placeopt/build-manifest.json"
    manifest.write_text(
        json.dumps({**json.loads(manifest.read_text()), "ecc_tools_placeopt_api_version": 2})
    )

    def invoke(spec):
        assert _stages(step)["run placement"]["state"] == StateEnum.Ongoing
        (spec.cwd / "result").mkdir()
        if spec.backend == "gpu":
            return gpu_failure(spec)
        (spec.cwd / "out.def").write_bytes(b"partial")
        if status == "exception":
            raise RuntimeError("runner failed")
        if status == "violated":
            return result_report(spec, raw="{")
        code = -11 if status == "crashed" else 1
        return replace(result_report(spec, code=code), timed_out=status == "timed_out")

    managed.invoke.side_effect = invoke
    with active_managed_runner(managed):
        if status == "exception":
            with pytest.raises(RuntimeError, match="runner failed"):
                adapter.execute_workspace_step(tool, workspace, step, None)
        else:
            report = adapter.execute_workspace_step(tool, workspace, step, None)
            assert report.status == status
            gpu_result = report.invocations[0].tool_result
            assert gpu_result is not None and gpu_result["phase"] == "gpu_initialization"
    gpu, cpu = [call.args[0] for call in managed.invoke.call_args_list]
    assert (gpu.backend, cpu.backend) == ("gpu", "cpu")
    assert gpu.cwd.parent == cpu.cwd.parent
    assert not gpu.cwd.parent.exists()
    assert {key: s["state"] for key, s in _stages(step).items()} == {
        "load data": StateEnum.Success,
        "run placement": StateEnum.Incomplete,
        "save data": StateEnum.Unstart,
        "analysis": StateEnum.Unstart,
    }


@pytest.mark.parametrize("invalid_telemetry", [False, True])
def test_publication_failure(
    workspace,
    step,
    tool,
    placement_runner,
    placement_telemetry,
    db_engine,
    installed_binary,
    invalid_telemetry,
):
    workspace.parameters.data["place.gpu"] = 0
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        if invalid_telemetry:
            placement_telemetry["rc_provenance"] = "tech_lef_fallback"
            with pytest.raises(StepDiagnosticError, match="Unauthorized RC fallback"):
                adapter.execute_workspace_step(tool, workspace, step, None)
        else:
            assert isinstance(ecc_runner.save_data, Mock)
            ecc_runner.save_data.return_value = False
            assert adapter.execute_workspace_step(tool, workspace, step, None).status == "failed"
    assert not placement_runner.invoke.call_args.args[0].cwd.parent.exists()
    assert {key: s["state"] for key, s in _stages(step).items()} == {
        "load data": StateEnum.Success,
        "run placement": StateEnum.Success,
        "save data": StateEnum.Incomplete,
        "analysis": StateEnum.Unstart,
    }


def _assert_readable_and_isolated(path):
    metadata = path.stat()
    assert (metadata.st_mode & 0o777, metadata.st_nlink) == (0o644, 1)


def test_isolated_design_and_progress_permissions(tmp_path):
    src = tmp_path / "source"
    src.write_bytes(b"data")
    src.chmod(0o600)
    out_def, out_v = artifacts.materialize_isolated_outputs(
        src, src, tmp_path / "out.def.gz", tmp_path / "out.v.gz"
    )
    progress = artifacts._copy_isolated_file(src, tmp_path / "progress.jsonl")
    for path in (out_def, out_v, progress):
        _assert_readable_and_isolated(path)
    assert src.stat().st_mode & 0o777 == 0o600


def test_clock_tree_epoch_permissions(workspace, make_step, tmp_path):
    step = make_step(StepEnum.CTS.value)
    module = Mock()
    module.geometry_snapshot_save.side_effect = lambda **kw: write_manifest(
        kw["output_dir"], epoch=1
    )
    source = tmp_path / "clock_tree"
    source.mkdir()
    for filename in CLOCK_TREE_FILENAMES.values():
        (source / filename).write_bytes(b"clock tree")
    assert ecc_runner._save_geometry_snapshot(
        workspace, step, module, native_tree=native_clock_tree(source)
    )
    fields = validate_manifest(step.output.geometry_manifest)
    for key, filename in CLOCK_TREE_FILENAMES.items():
        assert fields[key] == f"epochs/1/{filename}"
        _assert_readable_and_isolated(step.output.geometry / fields[key])
