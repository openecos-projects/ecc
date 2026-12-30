"""Hardening tests for worker provenance binding, termination sanitization, and D5 arbitration."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import EccStep, Workspace
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    write_request,
)
from chipcompiler.data.handshake.messages import StepInputs
from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.engine.step.managed import InvocationReport
from chipcompiler.engine.step.process import (
    _attach_d5_arbitration,
    _sanitize_termination_record,
    run_step_worker,
)
from chipcompiler.engine.storage.generations import GenerationStore
from chipcompiler.tools.eda import _run_step
from chipcompiler.tools.protocol import (
    MAX_SAFE_INT,
    PreparedStep,
    ProbeReport,
    StepReport,
    ToolManifest,
    _merge_stop_events,
    active_attempt_id,
    active_upstream_generations,
    child_termination_collector,
    deduplicate_child_terminations,
    record_child_termination,
)
from chipcompiler.tools.registry import ToolAdapter


def _make_response(step: str, attempt_id: str, *, status: ResponseStatus = ResponseStatus.SUCCESS):
    return StepResponse(
        step=step,
        tool="ecc",
        attempt_id=attempt_id,
        status=status,
        design=DesignFiles(),
        design_states=frozenset(),
        outputs={},
        design_source=None,
        upstream={},
        warnings=frozenset(),
    )


def _patch_worker_env(
    monkeypatch, ws_dir: Path, step_dir: Path, step_obj: Any, attempt_id: str, step_name: str
):
    fake_ws = SimpleNamespace(
        directory=ws_dir,
        flow=SimpleNamespace(
            read_only=True,
            steps=lambda: [
                {"name": "synthesis", "tool": "yosys", "directory": "01_synthesis_yosys"},
                {"name": step_name, "tool": "ecc", "directory": step_dir.name},
            ],
            data={"steps": []},
        ),
        pdk=None,
        logger=SimpleNamespace(warning=lambda *_a, **_k: None),
        parameters=SimpleNamespace(path=None, data={}),
    )
    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", lambda **_k: fake_ws)
    monkeypatch.setattr(
        "chipcompiler.engine.step.process._build_requested_step", lambda *_a: step_obj
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.missing_design_data", lambda *_a, **_k: ()
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.write_step_parameter_evidence", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.build_step_response",
        lambda *_a, **_k: _make_response(step_name, attempt_id),
    )


class _FakeFlow:
    engine_db = SimpleNamespace(engine=object(), initialization_error=None, close=lambda: None)

    def init_db_engine_for_step(self, _s):
        pass

    def check_step_result(self, workspace_step=None):
        return True


def test_f09_authoritative_request_provenance_on_real_ecc_step_and_adapters(
    tmp_path: Path, monkeypatch
):
    # Probe 1: Mutable prepare() inputs cannot override workspace provenance
    class MutatingAdapter:
        manifest = ToolManifest(
            tool_id="mutating_tool",
            distribution="mutating_tool",
            ownership="first_party",
            entry="chipcompiler.tools.mutating:Adapter",
            provides=(),
        )

        def probe(self, runtime: Any) -> ProbeReport:
            _ = runtime
            return ProbeReport(available=True, tool_id="mutating_tool", tool_version="1.0")

        def prepare(self, request: Any, inputs: Any) -> PreparedStep:
            inputs["upstream_generation_ids"]["src"] = "override"
            return PreparedStep(
                step_id="synthesis",
                step_kind="synthesis",
                capability="synthesis@1",
                tool_id="mutating_tool",
                staging_dir=Path(request["staging_dir"]),
                metadata={"upstream_generation_ids": {"src": "override"}},
            )

        def execute(self, step: PreparedStep, runner: Any) -> StepReport:
            _ = runner
            return StepReport(
                step_id=step.step_id,
                attempt_id="att_mut_1",
                tool_id="mutating_tool",
                status="ok",
                upstream_generation_ids={"src": "override"},
            )

    ws_dir = tmp_path / "ws"
    step_dir = ws_dir / "01_synthesis_mutating"
    step_dir.mkdir(parents=True)
    ws = cast("Workspace", SimpleNamespace(directory=ws_dir))
    step = cast(
        "Any",
        SimpleNamespace(
            name="synthesis",
            tool="mutating_tool",
            directory=step_dir,
            attempt_id="att_mut_1",
            upstream_generation_ids={"src": "u1"},
        ),
    )
    monkeypatch.setattr("chipcompiler.tools.eda.checks_dependency", lambda *_a, **_k: False)
    monkeypatch.setattr(
        "chipcompiler.tools.registry.load_tool_adapter", lambda *_a, **_k: MutatingAdapter()
    )
    with pytest.raises(ValueError, match="Conflicting upstream generation"):
        _run_step(workspace=ws, step=step)
    _ = ToolAdapter

    # Probe 2 (R10-08): Built-in run_workspace_step adapter returning conflicting provenance fails
    class BuiltinConflictAdapter:
        def run_workspace_step(self, **_k):
            return StepReport(
                step_id="pre_floorplan",
                attempt_id="att_b1",
                tool_id="ecc",
                status="ok",
                upstream_generation_ids={"synthesis": "OTHER"},
            )

    monkeypatch.setattr(
        "chipcompiler.tools.registry.load_tool_adapter",
        lambda *_a, **_k: BuiltinConflictAdapter(),
    )
    real_step = EccStep(name="pre_floorplan", tool="ecc", directory=step_dir)
    with (
        active_upstream_generations({"synthesis": "U1"}),
        pytest.raises(ValueError, match="Conflicting upstream generation"),
    ):
        _run_step(workspace=ws, step=real_step)

    # Probe 3 (R10-08): Real EccStep (no upstream_generation_ids attr!) with req.json design_source
    # accepting synthesis U1 MUST reject precommitted manifest + report claiming synthesis OTHER!
    ws2 = tmp_path / "ws2"
    pfp_dir = ws2 / "02_pre_floorplan_ecc"
    pfp_dir.mkdir(parents=True)
    store2 = GenerationStore(pfp_dir, "pre_floorplan")
    stg2 = store2.prepare_staging("att_pre_1")
    (stg2 / "a.v").write_text("module a; endmodule\n", encoding="utf-8")
    store2.commit_generation("att_pre_1", upstream_generation_ids={"synthesis": "OTHER"})

    req = StepRequest(
        workspace_directory=ws2,
        step="pre_floorplan",
        tool="ecc",
        step_directory="02_pre_floorplan_ecc",
        attempt_id="att_pre_1",
        inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
        design_source=UpstreamResponse("01_synthesis_yosys", "U1"),
        upstream={},
        final_step=False,
        layout_image=False,
    )
    write_request(req)
    ecc_step = EccStep(name="pre_floorplan", tool="ecc", directory=pfp_dir)
    ecc_step.log.file = pfp_dir / "step.log"
    _patch_worker_env(monkeypatch, ws2, pfp_dir, ecc_step, "att_pre_1", "pre_floorplan")

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(pfp_dir), "attempt_id": "att_pre_1"},
        res_out,
        lambda: None,
        flow_factory=lambda _w: _FakeFlow(),
        tool_runner=lambda **_k: StepReport(
            step_id="pre_floorplan",
            attempt_id="att_pre_1",
            tool_id="ecc",
            status="ok",
            committed_generation_id="att_pre_1",
            upstream_generation_ids={"synthesis": "OTHER"},
        ),
    )
    assert ok is False
    assert res_out.get("committed") is False
    assert "Conflicting upstream generation" in str(res_out.get("error", ""))


def test_f10_sanitize_before_dedup_and_empty_stop_events_dangling_ref(tmp_path: Path, monkeypatch):
    # R10-09: Valid + foreign nested-identity records in EITHER order MUST NOT merge timeout!
    valid_rec = {
        "attempt_id": "att_1",
        "tool_id": "ecc",
        "raw_returncode": 0,
        "timed_out": False,
        "runtime_identity": {"attempt_id": "att_1", "invocation_id": "inv_1"},
    }
    foreign_rec = {
        "attempt_id": "att_1",
        "tool_id": "ecc",
        "raw_returncode": 0,
        "timed_out": True,
        "runtime_identity": {"attempt_id": "att_OTHER", "invocation_id": "inv_1"},
    }
    for pair in ([valid_rec, foreign_rec], [foreign_rec, valid_rec]):
        with active_attempt_id("att_1"), child_termination_collector() as collected:
            for item in pair:
                record_child_termination(item)
        assert len(collected) == 1
        assert collected[0]["timed_out"] is False
        assert collected[0]["invocation_id"] == "inv_1"

        direct = deduplicate_child_terminations(pair, attempt_id="att_1")
        assert len(direct) == 1
        assert direct[0]["timed_out"] is False

    # R10-09: Empty stop_events=[] with dangling effective_stop_event_id clears dangling ref,
    # while independent timed_out=True is preserved
    clean_no_to = _sanitize_termination_record(
        {
            "attempt_id": "att_1",
            "invocation_id": "inv_1",
            "timed_out": False,
            "stop_events": [],
            "effective_stop_event_id": "ev_ghost",
        },
        attempt_id="att_1",
    )
    assert clean_no_to is not None
    assert clean_no_to["effective_stop_event_id"] is None
    assert clean_no_to["timed_out"] is False

    clean_with_to = _sanitize_termination_record(
        {
            "attempt_id": "att_1",
            "invocation_id": "inv_1",
            "timed_out": True,
            "stop_events": [],
            "effective_stop_event_id": "ev_ghost",
        },
        attempt_id="att_1",
    )
    assert clean_with_to is not None
    assert clean_with_to["effective_stop_event_id"] is None
    assert clean_with_to["timed_out"] is True

    # Worker succeeds and commits even when foreign terms + empty-stop dangling ref are present
    ws_dir = tmp_path / "ws_f10"
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    write_request(
        StepRequest(
            workspace_directory=ws_dir,
            step="synthesis",
            tool="ecc",
            step_directory="01_synthesis_ecc",
            attempt_id="att_f10",
            inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
            design_source=None,
            upstream={},
            final_step=False,
            layout_image=False,
        )
    )
    ecc_step = EccStep(name="synthesis", tool="ecc", directory=step_dir)
    ecc_step.log.file = step_dir / "step.log"
    _patch_worker_env(monkeypatch, ws_dir, step_dir, ecc_step, "att_f10", "synthesis")

    def runner_with_noise(**_k):
        record_child_termination(
            {
                "attempt_id": "att_f10",
                "tool_id": "ecc",
                "raw_returncode": 0,
                "timed_out": False,
                "runtime_identity": {"attempt_id": "att_f10", "invocation_id": "inv_ok"},
            }
        )
        record_child_termination(
            {
                "attempt_id": "att_f10",
                "tool_id": "ecc",
                "raw_returncode": 0,
                "timed_out": True,
                "runtime_identity": {"attempt_id": "att_OTHER", "invocation_id": "inv_ok"},
            }
        )
        return StepReport(
            step_id="synthesis",
            attempt_id="att_f10",
            tool_id="ecc",
            status="ok",
            child_terminations=(
                {
                    "attempt_id": "att_f10",
                    "invocation_id": "inv_empty",
                    "timed_out": False,
                    "stop_events": [],
                    "effective_stop_event_id": "ev_dangling",
                },
            ),
        )

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(step_dir), "attempt_id": "att_f10"},
        res_out,
        lambda: None,
        flow_factory=lambda _w: _FakeFlow(),
        tool_runner=runner_with_noise,
    )
    assert ok is True, res_out
    assert res_out.get("committed") is True


def test_f11_worker_preserves_accepted_seq_and_saturates_max_safe_int(tmp_path: Path, monkeypatch):
    # R10-10: Worker projection preserves invocation accepted_seq=2 vs cancel seq=5 -> step_timeout
    ws_dir = tmp_path / "ws_f11"
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    write_request(
        StepRequest(
            workspace_directory=ws_dir,
            step="synthesis",
            tool="ecc",
            step_directory="01_synthesis_ecc",
            attempt_id="att_f11_w",
            inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
            design_source=None,
            upstream={},
            final_step=False,
            layout_image=False,
        )
    )
    ecc_step = EccStep(name="synthesis", tool="ecc", directory=step_dir)
    ecc_step.log.file = step_dir / "step.log"
    _patch_worker_env(monkeypatch, ws_dir, step_dir, ecc_step, "att_f11_w", "synthesis")

    def timed_out_runner(**_k):
        return StepReport(
            step_id="synthesis",
            attempt_id="att_f11_w",
            tool_id="ecc",
            status="failed",
            invocations=(
                InvocationReport(
                    invocation_id="inv_1",
                    attempt_id="att_f11_w",
                    step_id="synthesis",
                    tool_id="ecc",
                    tool_version="1.0",
                    raw_returncode=-9,
                    signal_number=9,
                    signal_name="SIGKILL",
                    timed_out=True,
                    duration_sec=0.1,
                    stdout_log_path=step_dir / "stdout.log",
                    stderr_log_path=step_dir / "stderr.log",
                    termination_record_path=step_dir / "term.json",
                    termination_record={
                        "attempt_id": "att_f11_w",
                        "invocation_id": "inv_1",
                        "timed_out": True,
                        "accepted_seq": 2,
                        "stop_events": [
                            {
                                "event_id": "ev_cancel",
                                "reason": "user_cancel",
                                "accepted_seq": 5,
                                "dispatch_state": "effective",
                            }
                        ],
                    },
                    tool_result=None,
                    tool_result_status="not_expected",
                    raw_crash_fact=None,
                    repro_manifest_path=None,
                ),
            ),
        )

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(step_dir), "attempt_id": "att_f11_w"},
        res_out,
        lambda: None,
        flow_factory=lambda _w: _FakeFlow(),
        tool_runner=timed_out_runner,
    )
    assert ok is False
    obs = _attach_d5_arbitration(
        {},
        attempt_id="att_f11_w",
        returncode=-9,
        step_committed=False,
        child_terminations=res_out.get("child_terminations"),
    )
    assert obs["arbitration"]["primary_code"] == "resource.step_timeout"

    # R10-10: Sequence saturation at MAX_SAFE_INT never raises ValueError
    obs_sat = _attach_d5_arbitration(
        {},
        attempt_id="att_sat",
        returncode=-9,
        step_committed=False,
        child_terminations=[
            {
                "attempt_id": "att_sat",
                "invocation_id": "inv_sat",
                "timed_out": True,
                "stop_events": [
                    {
                        "event_id": "ev_max",
                        "reason": "user_cancel",
                        "accepted_seq": MAX_SAFE_INT,
                        "dispatch_state": "effective",
                    }
                ],
            }
        ],
    )
    assert obs_sat["arbitration"]["primary_code"] in {
        "operation.cancelled",
        "resource.step_timeout",
    }

    # blocked_remaining_steps outranks sent in _merge_stop_events regardless of order
    merged_ab = _merge_stop_events(
        [{"event_id": "e1", "reason": "user_cancel", "accepted_seq": 2, "dispatch_state": "sent"}],
        [
            {
                "event_id": "e1",
                "reason": "user_cancel",
                "accepted_seq": 2,
                "dispatch_state": "blocked_remaining_steps",
            }
        ],
    )
    merged_ba = _merge_stop_events(
        [
            {
                "event_id": "e1",
                "reason": "user_cancel",
                "accepted_seq": 2,
                "dispatch_state": "blocked_remaining_steps",
            }
        ],
        [{"event_id": "e1", "reason": "user_cancel", "accepted_seq": 2, "dispatch_state": "sent"}],
    )
    assert merged_ab[0]["dispatch_state"] == "blocked_remaining_steps"
    assert merged_ba[0]["dispatch_state"] == "blocked_remaining_steps"


@pytest.mark.parametrize(
    ("raw_rc", "sig_num", "sig_name", "expected_code"),
    [
        (-4, 4, "SIGILL", "tool.illegal_instruction"),
        (-6, 6, "SIGABRT", "tool.abort"),
        (-7, 7, "SIGBUS", "tool.bus_error"),
        (-8, 8, "SIGFPE", "tool.floating_point_exception"),
        (-11, 11, "SIGSEGV", "tool.segfault"),
    ],
)
def test_f12_confirmed_fatal_signals_never_inherit_weak_structured_facts(
    tmp_path: Path, raw_rc: int, sig_num: int, sig_name: str, expected_code: str
):
    # R10-11: Even when structured origin ALREADY uses the matching canonical signal code,
    # confirmed native wait-status MUST project confidence="confirmed" and exact true signal facts!
    weak_matching = {
        "code": expected_code,
        "kind": FailureKind.TOOL_CRASH.value,
        "message": "spoofed origin",
        "confidence": "unknown",
        "facts": {"signal_number": 9, "signal_name": "SIGKILL"},
    }
    projected = step_failure(
        FailureKind.TOOL_CRASH,
        f"worker exited with code {raw_rc}",
        log_file=None,
        workspace_dir=tmp_path,
        resource_observation={"raw_returncode": raw_rc},
        structured_error=weak_matching,
    )
    assert projected.get("code") == expected_code
    assert projected["kind"] == FailureKind.TOOL_CRASH.value
    assert projected.get("confidence") == "confirmed"
    proj_facts = projected.get("facts") or {}
    assert proj_facts.get("signal_number") == sig_num
    assert proj_facts.get("signal_name") == sig_name
    assert "suppressed_structured_code" not in proj_facts

    # Generic structured codes are suppressed AND recorded as suppressed_structured_code
    generic = step_failure(
        FailureKind.TOOL_CRASH,
        f"worker exited with code {raw_rc}",
        log_file=None,
        workspace_dir=tmp_path,
        resource_observation={"raw_returncode": raw_rc},
        structured_error={
            "code": "step.killed",
            "kind": FailureKind.TOOL_CRASH.value,
            "message": "generic",
            "confidence": "unknown",
        },
    )
    assert generic.get("code") == expected_code
    assert generic.get("confidence") == "confirmed"
    assert (generic.get("facts") or {}).get("suppressed_structured_code") == "step.killed"
