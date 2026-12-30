import gzip
import hashlib
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.protocol.termination import active_attempt_id
from chipcompiler.runtime.spi.tool import (
    BoundCapabilities,
    ExtractionContext,
    PreparedStep,
    ProbeContext,
    ProbeReport,
    ResolvedFailure,
    active_managed_runner,
    safe_run_extractor,
)
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc_placeopt import adapter
from chipcompiler.tools.ecc_placeopt.extractor import (
    PlaceOptDiagnosticExtractor,
    load_placeopt_local_rules,
)
from chipcompiler.tools.ecc_placeopt.fallback import (
    PersistentFallbackSlotStore,
    PlaceOptFallbackPolicy,
    cpu_arguments,
)
from test.tools.ecc_placeopt._managed import gpu_failure, result_report

FAILURE = ResolvedFailure(
    root_execution_id="root",
    step_id="placement",
    attempt_id="attempt",
    tool_id="placeopt",
    phase="gpu_initialization",
    solver_started=False,
    trusted_typed_gpu_failure=True,
    independent_native_crash=False,
    kernel_oom_killed=False,
    effective_stop=False,
)
CAPS = BoundCapabilities(fallback_already_used=False, budget_and_deadline_available=True)


@pytest.mark.parametrize(
    ("failure", "caps"),
    [
        ({"tool_id": "ecc"}, {}),
        ({"phase": "solver"}, {}),
        ({"trusted_typed_gpu_failure": False}, {}),
        ({"solver_started": True}, {}),
        ({"independent_native_crash": True}, {}),
        ({"kernel_oom_killed": True}, {}),
        ({"effective_stop": True}, {}),
        ({}, {"fallback_already_used": True}),
        ({}, {"budget_and_deadline_available": False}),
        ({}, {"available_backends": ("gpu",)}),
    ],
)
def test_each_failed_predicate_vetoes_fallback(failure, caps):
    assert (
        PlaceOptFallbackPolicy().propose(replace(FAILURE, **failure), replace(CAPS, **caps)) is None
    )


@pytest.mark.parametrize("tool_id", ["placeopt", "ecc-placeopt"])
def test_single_retry_slot_persists_across_workers(tmp_path, tool_id):
    proposal = PlaceOptFallbackPolicy().propose(replace(FAILURE, tool_id=tool_id), CAPS)
    assert proposal is not None
    assert (proposal.slot_key, proposal.target_backend, proposal.preserved_impact) == (
        ("root", "placement", "gpu_to_cpu"),
        "cpu",
        "degraded",
    )
    store = PersistentFallbackSlotStore(tmp_path)
    assert not store.is_consumed(proposal.slot_key)
    assert store.try_acquire_slot(
        proposal, new_attempt_id="retry", original_failure_attempt_id="first"
    )
    restarted = PersistentFallbackSlotStore(tmp_path)
    assert restarted.is_consumed(proposal.slot_key)
    assert not restarted.try_acquire_slot(
        proposal, new_attempt_id="second", original_failure_attempt_id="other"
    )
    (slot,) = tmp_path.glob("*.json")
    assert json.loads(slot.read_text())["new_attempt_id"] == "retry"


@pytest.mark.parametrize(
    "flag", ["--checkpoint-dir", "--rt-temp-dir", "--cts-work-dir", "--macro-tcl"]
)
def test_cpu_arguments_relocate_scratch_outputs_and_preserve_inputs(tmp_path, flag):
    gpu, cpu = tmp_path / "gpu", tmp_path / "cpu"
    fixed = ("ecc-placeopt", "--def", str(gpu / "seed.def"), "--config", str(tmp_path / "config"))
    original = (*fixed, flag, str(gpu / "nested/work"), "--set", "gpu=0")
    expected = (*fixed, flag, str(cpu / "nested/work"), "--set", "gpu=0")
    assert cpu_arguments(original, gpu, cpu) == expected


def test_probe_follows_runtime_presence_and_manifest_version(tool, installed_binary):
    assert tool.probe(ProbeContext()) == ProbeReport(
        available=True, tool_id="placeopt", tool_version="2.3.1", binary_path=str(installed_binary)
    )
    installed_binary.unlink()
    assert tool.probe(ProbeContext()) == ProbeReport(
        available=False, tool_id="placeopt", reason="ecc-placeopt not found"
    )


def test_prepare_isolates_child_environment(tool, request_data, monkeypatch, tmp_path):
    monkeypatch.setenv("_MEIPASS", str(tmp_path))
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/external")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "bundled"))
    monkeypatch.setenv("ECOS_TOOL_RESULT_PATH", "parent.json")
    prepared = tool.prepare(
        {**request_data, "threads": 4, "env": {"CUSTOM": "yes"}},
        {"upstream_generation_ids": {"floorplan": "gen1"}},
    )
    assert isinstance(prepared, PreparedStep)
    (spec,) = prepared.invocation_specs
    assert isinstance(spec, InvocationSpec)
    assert spec.argv == request_data["argv"]
    assert spec.cwd == prepared.staging_dir == request_data["staging_dir"]
    assert spec.tool_result_path == spec.cwd / "tool-result.v1.json"
    assert (spec.capability, spec.backend, spec.threads) == ("placement.global@1", "gpu", 4)
    assert spec.upstream_generation_ids == {"floorplan": "gen1"}
    assert not spec.inherit_env
    assert {
        "CUSTOM": "yes",
        "ECOS_BACKEND": "gpu",
        "LD_LIBRARY_PATH": "/external",
    }.items() <= spec.env.items()
    assert not {"PYTHONPATH", "ECOS_TOOL_RESULT_PATH", "LD_LIBRARY_PATH_ORIG"} & spec.env.keys()


@pytest.mark.parametrize(
    ("payload", "raw", "status"),
    [
        ({"attempt_id": "stale"}, None, "invalid"),
        ({"tool_id": "ecc"}, None, "invalid"),
        ({"pass_id": "other"}, None, "invalid"),
        ({"invocation_id": "other"}, None, "invalid"),
        ({"status": "failed"}, None, "failed"),
        ({}, "{", "invalid"),
    ],
)
def test_zero_exit_cannot_mask_bad_tool_result(tool, request_data, managed, payload, raw, status):
    managed.invoke.side_effect = lambda spec: result_report(spec, payload=payload, raw=raw)
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "violated"
    assert [r.tool_result_status for r in report.invocations] == [status]


@pytest.mark.parametrize(
    ("code", "timeout", "expected"),
    [(3, False, "failed"), (-11, False, "crashed"), (-9, True, "timed_out")],
)
def test_process_failure_overrides_successful_result(
    tool, request_data, managed, code, timeout, expected
):
    managed.invoke.side_effect = lambda spec: replace(
        result_report(spec, code=code), timed_out=timeout
    )
    assert tool.execute(tool.prepare(request_data, {}), managed).status == expected
    managed.invoke.assert_called_once()


@pytest.mark.parametrize(
    ("request_patch", "failure_patch"),
    [
        ({"backend": "cpu"}, {}),
        ({"available_backends": ("gpu",)}, {}),
        ({"budget_and_deadline_available": False}, {}),
        ({}, {"solver_started": True}),
        ({}, {"solver_started": None}),
        ({}, {"phase": "solver"}),
        ({}, {"observations": []}),
    ],
)
def test_ineligible_gpu_failure_never_retries(
    tool, request_data, managed, request_patch, failure_patch
):
    managed.invoke.side_effect = lambda spec: gpu_failure(spec, **failure_patch)
    report = tool.execute(tool.prepare(request_data | request_patch, {}), managed)
    assert report.status == "failed"
    managed.invoke.assert_called_once()


def test_gpu_failure_with_corrupt_output_is_rejected_before_retry(tool, request_data, managed):
    def invoke(spec):
        (spec.cwd / "out.def").write_bytes(b"partial")
        return gpu_failure(
            spec, artifacts=[{"role": "def", "rel_path": "out.def", "sha256": "0" * 64}]
        )

    managed.invoke.side_effect = invoke
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "violated"
    managed.invoke.assert_called_once()


def test_oom_kill_blocks_retry_even_with_gpu_init_observation(tool, request_data, managed):
    oom = {
        "rule_id": "placeopt.gpu_init_failure",
        "rule_version": 1,
        "severity": "error",
        "summary": "CUDA out of memory",
        "facts": {"cuda_error": "cudaErrorMemoryAllocation"},
    }
    managed.invoke.side_effect = lambda spec: replace(
        gpu_failure(spec, observations=[oom]),
        termination_record={"resource_events": [{"kind": "oom_kill"}]},
    )
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == "failed"
    (diagnostic,) = report.diagnostics
    assert diagnostic["code"] == "tool.gpu_runtime_failed"
    assert diagnostic["facts"] == oom["facts"]
    managed.invoke.assert_called_once()


@pytest.mark.parametrize("stale_read", [False, True])
def test_retry_is_once_per_execution_even_when_cpu_fails(
    tool, request_data, managed, monkeypatch, stale_read
):
    managed.invoke.side_effect = gpu_failure
    prepared = tool.prepare(request_data, {})
    assert tool.execute(prepared, managed).status == "failed"
    if stale_read:
        # Simulate another worker claiming the slot after the advisory check.
        monkeypatch.setattr(PersistentFallbackSlotStore, "is_consumed", lambda self, key: False)
    assert tool.execute(prepared, managed).status == "failed"
    gpu, cpu, again = [c.args[0] for c in managed.invoke.call_args_list]
    assert gpu == again
    assert (gpu.backend, cpu.backend) == ("gpu", "cpu")
    assert cpu.argv == ("ecc-placeopt", "--output-def", str(cpu.cwd / "out.def"), "--set", "gpu=0")
    assert cpu.cwd != gpu.cwd and cpu.tool_result_path.is_relative_to(cpu.cwd)
    assert cpu.env["CUDA_VISIBLE_DEVICES"] == "" and cpu.env["ECOS_BACKEND"] == "cpu"


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("CUDA initialization failed", "tool.gpu_runtime_failed"),
        ("PlacementInfeasible", "placement.area_or_density_infeasible"),
        ("NumericalDivergence", "placement.numerical_divergence"),
        ("missing minimum corner", "artifact.missing"),
        ("CapTableLoadError", "artifact.corrupt_or_stale"),
        ("detailed_route_handoff", "tool.protocol_violation"),
        ("post_dr_spef_eco", "tool.protocol_violation"),
        ("unauthorized RC fallback", "tool.protocol_violation"),
        ("detailed_route_failed", "tool.unclassified_failure"),
    ],
)
def test_local_rules_classify_and_deduplicate_log_evidence(message, code):
    context = ExtractionContext(
        "placement", "attempt", "placeopt", "1.0", "ecc_placeopt", load_placeopt_local_rules()
    )
    records = safe_run_extractor(
        PlaceOptDiagnosticExtractor(), {"stderr": message, "stdout": message}, context
    )
    assert [r["code"] for r in records] == [code]


@pytest.mark.parametrize(
    ("rule", "status", "code"),
    [
        ("unknown", "violated", "tool.protocol_violation"),
        ("numerical_divergence", "failed", "placement.numerical_divergence"),
    ],
)
def test_non_gpu_observations_never_retry(tool, request_data, managed, rule, status, code):
    obs = {"rule_id": f"placeopt.{rule}", "rule_version": 1, "severity": "error", "summary": rule}
    managed.invoke.side_effect = lambda spec: gpu_failure(spec, observations=[obs])
    report = tool.execute(tool.prepare(request_data, {}), managed)
    assert report.status == status
    assert [d["code"] for d in report.diagnostics] == [code]
    managed.invoke.assert_called_once()


@pytest.mark.parametrize("retry", [False, True])
def test_workspace_publishes_only_winning_attempt(
    workspace, step, tool, placement_runner, db_engine, installed_binary, placement_telemetry, retry
):
    workspace.parameters.data.update(
        {
            "place.gpu": int(retry),
            "place.target_density": 0.67,
            "timing_opt.hold_margin": 0.15,
            "run_analysis": False,
        }
    )

    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        report = adapter.execute_workspace_step(tool, workspace, step, None)
    assert report.status == "ok"
    specs = [c.args[0] for c in placement_runner.invoke.call_args_list]
    assert [s.backend for s in specs] == (["gpu", "cpu"] if retry else ["cpu"])
    assert all(not s.cwd.parent.exists() for s in specs)
    assert all(s.attempt_id == "attempt" for s in specs)
    analysis = step.directory / "analysis"
    assert json.loads((analysis / "telemetry.json").read_text()) == placement_telemetry
    assert json.loads((analysis / "ppa.json").read_text()) == {"area": 123}
    effective = json.loads((analysis / "effective-config.json").read_text())
    assert effective["argv"] == list(specs[-1].argv)
    assert effective["backend"] == "cpu" and effective["effective_params"]["gpu"] == 0
    assert effective["requested_params"]["gpu"] == int(retry)
    assert (effective["hold_margin_requested_ns"], effective["hold_margin_effective_ns"]) == (
        0.15,
        0.11,
    )
    assert effective["clamping_reasons"]
    receipt = json.loads((analysis / "parameter-consumption.v1.json").read_text())
    assert receipt["attempt_id"] == effective["attempt_id"] == "attempt"
    config = step.directory / "config/placement.json"
    assert receipt["params_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()
    values = {r["param"]: r["value"] for r in receipt["records"]}
    assert (values["place.target_density"], values["timing_opt.hold_margin"]) == (0.67, 0.11)
    assert step.output.def_.stat().st_nlink == step.output.verilog.stat().st_nlink == 1
    assert gzip.decompress(step.output.def_.read_bytes()) == b"DESIGN core ;"
    assert gzip.decompress(step.output.verilog.read_bytes()) == b"module core; endmodule"
    db_engine.close.assert_called_once_with()


def test_unauthorized_rc_downgrade_blocks_publication(
    workspace, step, tool, placement_runner, db_engine, installed_binary, placement_telemetry
):
    table = workspace.pdk.root / "late.tbl"
    table.write_bytes(b"late")
    workspace.parameters.data["optimization"] = {
        "placeopt": {"captbl": str(table), "allow_rc_fallback": False}
    }

    placement_telemetry["rc_provenance"] = {"late": {"mode": "lef_rc"}}
    with (
        active_attempt_id("attempt"),
        active_managed_runner(placement_runner),
        pytest.raises(StepDiagnosticError, match="Unauthorized late RC fallback") as exc,
    ):
        adapter.execute_workspace_step(tool, workspace, step, None)
    assert exc.value.error.code == "tool.protocol_violation"
    assert not placement_runner.invoke.call_args.args[0].cwd.parent.exists()
    assert not step.output.def_.exists() and not step.output.verilog.exists()
    assert isinstance(ecc_runner.create_db_engine, Mock)
    ecc_runner.create_db_engine.assert_not_called()


def test_no_clock_routing_delegates_without_runtime(
    workspace, make_step, tool, monkeypatch, managed
):
    workspace.parameters.data["_flow"] = {"no_clock": True}
    step = make_step("routing")
    native = Mock(return_value=True)
    monkeypatch.setattr(ecc_runner, "run_routing", native)
    with active_managed_runner(managed):
        assert adapter.execute_workspace_step(tool, workspace, step, None).status == "ok"
    native.assert_called_once_with(workspace=workspace, step=step, ecc_module=None)
    managed.invoke.assert_not_called()
    assert not step.subflow.path.exists()
