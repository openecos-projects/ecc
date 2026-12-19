"""Round-10 executable regression suite closing F01–F12, F16, and F17."""

from __future__ import annotations

import ast
import hashlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import OriginDesign, StateEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument, FlowStepEntry
from chipcompiler.data.flow.ledger import (
    commit_step_generation_pointer,
    reset_step_record,
    save_ledger,
)
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepRequest,
    StepResponse,
    load_verified_response,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.messages import StepInputs
from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.data.step.generation_verify import (
    HEAD_NAME,
    MANIFEST_NAME,
    copy_file_to_staging_nofollow,
)
from chipcompiler.data.step.results import apply_step_results, persist_step_results, results_digest
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.reconcile import classify_workspace
from chipcompiler.engine.rerun import _built_on, run_resume, selected_step_names
from chipcompiler.engine.step.managed import InvocationReport
from chipcompiler.engine.step.process import (
    _attach_d5_arbitration,
    _sanitize_termination_record,
    run_step_worker,
)
from chipcompiler.engine.storage.generations import (
    ArtifactManifest,
    ArtifactResolver,
    GenerationCommitError,
    GenerationStore,
    ReaderPinRegistry,
    evaluate_resume_eligibility,
)
from chipcompiler.tools.eda import _run_step
from chipcompiler.tools.protocol import (
    PreparedStep,
    ProbeReport,
    StepReport,
    ToolManifest,
    _merge_stop_events,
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


def test_f01_parent_symlink_and_escaping_attempt_and_lock_root_validation(tmp_path: Path):
    step_dir = tmp_path / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    store = GenerationStore(step_dir, "synthesis")

    # Commit immutable generation A with output/net.v
    stg_a = store.prepare_staging("att_A")
    (stg_a / "output").mkdir()
    (stg_a / "output" / "net.v").write_text("module orig; endmodule\n", encoding="utf-8")
    store.commit_generation("att_A")
    gen_a_net = store.generations_root / "att_A" / "output" / "net.v"
    orig_bytes = gen_a_net.read_bytes()

    # Attack 1: .staging/att_B/output is a symlink to .generations/att_A/output
    stg_b = store.prepare_staging("att_B")
    (stg_b / "output").symlink_to(store.generations_root / "att_A" / "output")
    src = step_dir / "output" / "net.v"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("module tampered; endmodule\n", encoding="utf-8")

    with pytest.raises(GenerationCommitError) as exc_info:
        copy_file_to_staging_nofollow(
            stg_b,
            ("output", "net.v"),
            src,
            mode=0o444,
            error_cls=GenerationCommitError,
        )
    assert exc_info.value.code == "artifact.symlink_forbidden"
    # Immutable generation A was NEVER modified or unlinked!
    assert gen_a_net.read_bytes() == orig_bytes

    # Attack 2: Escaping attempt_id rejected by prepare_staging & commit_generation
    for bad_id in ("../other", "a/b", "..", ".", ".hidden", "head.json"):
        with pytest.raises(GenerationCommitError):
            store.prepare_staging(bad_id)
        with pytest.raises(GenerationCommitError):
            store.commit_generation(bad_id)

    # Attack 3: Symlinked .generations root rejected BEFORE creating .store.lock in target dir
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    sym_step = tmp_path / "02_sym_step"
    sym_step.mkdir()
    (sym_step / ".generations").symlink_to(victim_dir)
    sym_store = GenerationStore(sym_step, "synthesis")
    sym_stg = sym_store.prepare_staging("att_1")
    (sym_stg / "a.txt").write_text("x", encoding="utf-8")
    with pytest.raises(GenerationCommitError) as sym_exc:
        sym_store.commit_generation("att_1")
    assert sym_exc.value.code == "artifact.symlink_forbidden"
    assert not (victim_dir / ".store.lock").exists()


def test_f02_corrupt_head_suspends_gc_and_preserves_generations(tmp_path: Path):
    step_dir = tmp_path / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("gen_a")
    (stg / "net.v").write_text("module a; endmodule\n", encoding="utf-8")
    store.commit_generation("gen_a")

    # Corrupt head.json, instantiate a FRESH store (empty in-memory registry)
    store.head_path.write_text("{malformed-json", encoding="utf-8")
    fresh = GenerationStore(step_dir, "synthesis")
    deleted, retained = fresh.collect_garbage()
    assert deleted == []
    assert retained == ["gen_a"]
    assert (store.generations_root / "gen_a" / "net.v").is_file()
    assert fresh.pin_registry.try_claim_for_deletion("gen_a") is False
    assert "gen_a" in fresh.pin_registry.protected_generations()

    # Also test inconsistent Head (points to non-existent generation)
    store.head_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "active_generation_id": "gen_missing",
                "writer_generation": 2,
                "manifest_sha256": "0" * 64,
                "updated_at": 1.0,
            }
        ),
        encoding="utf-8",
    )
    fresh2 = GenerationStore(step_dir, "synthesis")
    deleted2, retained2 = fresh2.collect_garbage()
    assert deleted2 == []
    assert retained2 == ["gen_a"]
    assert (store.generations_root / "gen_a" / "net.v").is_file()


def test_f03_strict_committed_publication_and_utf8_mirror_and_step_binding(tmp_path: Path):
    step_dir = tmp_path / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    write_response(step_dir, _make_response("synthesis", "att_1"))

    # Missing Head -> strict committed mode MUST fail closed even with matching mirror
    assert (
        load_verified_response(
            step_dir,
            expected_attempt_id="att_1",
            expected_step="synthesis",
            require_committed=True,
        )
        is None
    )

    # Committed generation WITHOUT rsp.json entry in manifest -> strict mode MUST reject
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("att_1")
    (stg / "net.v").write_text("module m; endmodule\n", encoding="utf-8")
    res = store.commit_generation("att_1")
    assert (
        load_verified_response(
            step_dir,
            expected_attempt_id="att_1",
            expected_manifest_sha256=res.head.manifest_sha256,
            expected_step="synthesis",
            require_committed=True,
        )
        is None
    )

    # Committed generation WITH wrong step ("routing") inside rsp.json under "synthesis" Head
    stg_bad_step = store.prepare_staging("att_bad_step")
    write_response(stg_bad_step, _make_response("routing", "att_bad_step"))
    res_bad = store.commit_generation("att_bad_step")
    assert (
        load_verified_response(
            step_dir,
            expected_attempt_id="att_bad_step",
            expected_manifest_sha256=res_bad.head.manifest_sha256,
            expected_step="synthesis",
            require_committed=True,
        )
        is None
    )
    assert load_verified_response(step_dir, expected_attempt_id="att_bad_step") is None

    # Valid committed generation + invalid UTF-8 mirror -> transparently recovers without raising
    stg_ok = store.prepare_staging("att_ok")
    write_response(stg_ok, _make_response("synthesis", "att_ok"))
    res_ok = store.commit_generation("att_ok")
    (step_dir / "rsp.json").write_bytes(b"\xff\xfe\xfd")
    recovered = load_verified_response(
        step_dir,
        expected_attempt_id="att_ok",
        expected_manifest_sha256=res_ok.head.manifest_sha256,
        expected_step="synthesis",
        require_committed=True,
    )
    assert recovered is not None
    assert recovered.attempt_id == "att_ok"
    assert recovered.step == "synthesis"


def test_f04_and_f05_ledger_atomic_rollback_and_indivisible_pointer(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "home").mkdir(parents=True)
    step1_dir = ws / "01_synthesis_ecc"
    step2_dir = ws / "02_pre_floorplan_ecc"
    step1_dir.mkdir()
    step2_dir.mkdir()

    # Commit generation A then B on step 1
    store1 = GenerationStore(step1_dir, "synthesis")
    stg_a = store1.prepare_staging("gen_A")
    (stg_a / "a.v").write_text("a", encoding="utf-8")
    commit_a = store1.commit_generation("gen_A")

    stg_b = store1.prepare_staging("gen_B")
    (stg_b / "a.v").write_text("b", encoding="utf-8")
    commit_b = store1.commit_generation("gen_B", previous_active_generation_id="gen_A")

    flow = SimpleNamespace(
        path=ws / "home" / "flow.json",
        read_only=False,
        data={
            "steps": [
                {
                    "name": "synthesis",
                    "tool": "ecc",
                    "directory": "01_synthesis_ecc",
                    "state": StateEnum.Success.value,
                    "runtime": "0:0:1",
                    "peak memory (mb)": 10,
                },
                {
                    "name": "pre_floorplan",
                    "tool": "ecc",
                    "directory": "02_pre_floorplan_ecc",
                    "state": StateEnum.Unstart.value,
                    "runtime": "",
                    "peak memory (mb)": 0,
                },
            ]
        },
    )

    # F05: Reject stale pointer (gen_A) after Head already advanced to gen_B!
    assert (
        commit_step_generation_pointer(
            flow,
            "synthesis",
            commit_a.generation_id,
            commit_a.head.manifest_sha256,
        )
        is False
    )
    assert "active_generation_id" not in flow.data["steps"][0]
    assert "manifest_sha256" not in flow.data["steps"][0]

    # Commit valid pointer (gen_B) succeeds and persists BOTH fields indivisibly
    assert (
        commit_step_generation_pointer(
            flow,
            "synthesis",
            commit_b.generation_id,
            commit_b.head.manifest_sha256,
        )
        is True
    )
    doc = json.loads((ws / "home" / "flow.json").read_text(encoding="utf-8"))
    assert doc["steps"][0]["active_generation_id"] == "gen_B"
    assert doc["steps"][0]["manifest_sha256"] == commit_b.head.manifest_sha256

    # Reload via apply_step_results preserves matching pair
    reloaded = json.loads((ws / "home" / "flow.json").read_text(encoding="utf-8"))
    apply_step_results(reloaded, ws, digest_field="step_results_digest")
    assert reloaded["steps"][0]["active_generation_id"] == "gen_B"
    assert reloaded["steps"][0]["manifest_sha256"] == commit_b.head.manifest_sha256

    # Resetting record clears BOTH active_generation_id AND manifest_sha256
    reset_copy = cast("FlowStepEntry", dict(flow.data["steps"][0]))
    reset_step_record(reset_copy)
    assert "active_generation_id" not in reset_copy
    assert "manifest_sha256" not in reset_copy

    # F04: Make step 2's Head malformed; step 1's state.json write MUST roll back on WorkspaceError!
    before_state1 = (step1_dir / "state.json").read_text(encoding="utf-8")
    (step2_dir / ".generations").mkdir(parents=True)
    (step2_dir / ".generations" / HEAD_NAME).write_text("{corrupt", encoding="utf-8")
    flow.data["steps"][0]["runtime"] = "0:0:99"
    with pytest.raises(WorkspaceError):
        save_ledger(flow)
    # Step 1's state.json was restored to exact prior content!
    assert (step1_dir / "state.json").read_text(encoding="utf-8") == before_state1

    # Direct persist_step_results also rolls back on WorkspaceError
    modified_records = [
        {**flow.data["steps"][0], "runtime": "0:1:23"},
        flow.data["steps"][1],
    ]
    with pytest.raises(WorkspaceError):
        persist_step_results(ws, modified_records)
    assert (step1_dir / "state.json").read_text(encoding="utf-8") == before_state1
    _ = results_digest


def test_f06_production_resume_and_reconcile_detect_corrupted_artifact(tmp_path: Path):
    from chipcompiler.data.step import recorded_step_directory

    ws_dir = tmp_path / "ws"
    (ws_dir / "home").mkdir(parents=True)
    ledger = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "synthesis", "end_step": "synthesis", "skip_steps": []}
        ),
    )
    step_dir = ws_dir / recorded_step_directory(ledger["steps"][0])
    step_dir.mkdir(parents=True)
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("att_syn_1")
    (stg / "net.v").write_text("AAAA", encoding="utf-8")
    commit = store.commit_generation("att_syn_1")

    ledger["steps"][0]["state"] = StateEnum.Success.value
    ledger["steps"][0]["active_generation_id"] = commit.generation_id
    ledger["steps"][0]["manifest_sha256"] = commit.head.manifest_sha256
    (ws_dir / "home" / "flow.json").write_text(json.dumps(ledger), encoding="utf-8")
    (ws_dir / "home" / "params.toml").write_text(
        'schema_version = 4\n\n[flow]\nstart = "synthesis"\nend = "synthesis"\n',
        encoding="utf-8",
    )

    ws = Workspace(
        directory=ws_dir,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    flow = EngineFlow(ws)
    flow.workspace.flow.data = cast("FlowDocument", ledger)

    # Intact artifact -> eligible, selected is empty, classify_workspace is no_op
    assert selected_step_names(flow) == []
    assert run_resume(flow) == (True, (), None, None)
    assert classify_workspace(ws_dir).outcome == "no_op"

    # Tamper artifact WITHOUT changing byte size (4 bytes -> 4 bytes)
    (store.generations_root / "att_syn_1" / "net.v").write_text("BBBB", encoding="utf-8")
    assert evaluate_resume_eligibility(store).eligible is False
    assert selected_step_names(flow) == ["synthesis"]
    assert classify_workspace(ws_dir).outcome == "resume"


def test_f07_reader_pin_and_gc_no_lock_order_deadlock(tmp_path: Path):
    step_dir = tmp_path / "01_step"
    step_dir.mkdir()
    shared_registry = ReaderPinRegistry()
    store = GenerationStore(step_dir, "synthesis", pin_registry=shared_registry)

    stg_a = store.prepare_staging("gen_a")
    (stg_a / "f.txt").write_text("a", encoding="utf-8")
    store.commit_generation("gen_a")
    stg_b = store.prepare_staging("gen_b")
    (stg_b / "f.txt").write_text("b", encoding="utf-8")
    store.commit_generation("gen_b", previous_active_generation_id="gen_a")

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def pin_worker() -> None:
        try:
            barrier.wait(timeout=5)
            for i in range(40):
                pin = shared_registry.acquire_pin("gen_b", reader_instance_id=f"r_{i}")
                shared_registry.release_pin(pin)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def gc_worker() -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(40):
                store.collect_garbage()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=pin_worker)
    t2 = threading.Thread(target=gc_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not t1.is_alive(), "Deadlock detected in ReaderPin worker"
    assert not t2.is_alive(), "Deadlock detected in GC worker"
    assert errors == []


def test_f08_malformed_manifests_convert_to_typed_corruption(tmp_path: Path):
    step_dir = tmp_path / "01_step"
    step_dir.mkdir()
    store = GenerationStore(step_dir, "synthesis")
    resolver = ArtifactResolver(store)

    cases = [
        b"[]",
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "attempt_id": "gen_bad",
                "writer_generation": 1,
                "upstream_generation_ids": {},
                "files": None,
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "attempt_id": "gen_bad",
                "writer_generation": 1,
                "upstream_generation_ids": None,
                "files": [],
            }
        ).encode("utf-8"),
        # Missing required `files` field EVEN WHEN digest matches head.json!
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "attempt_id": "gen_bad",
                "writer_generation": 1,
                "upstream_generation_ids": {},
            }
        ).encode("utf-8"),
    ]

    for idx, payload in enumerate(cases):
        gen_id = f"gen_bad_{idx}"
        if b'"gen_bad"' in payload:
            payload = payload.replace(b'"gen_bad"', f'"{gen_id}"'.encode())
        gdir = store.generations_root / gen_id
        gdir.mkdir(parents=True, exist_ok=True)
        mpath = gdir / MANIFEST_NAME
        mpath.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        store.head_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "step_id": "synthesis",
                    "active_generation_id": gen_id,
                    "writer_generation": idx + 1,
                    "manifest_sha256": digest,
                    "updated_at": time.time(),
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(WorkspaceError) as exc_info:
            ArtifactManifest.from_file(mpath)
        assert exc_info.value.code == "artifact.corrupt_or_stale"
        assert resolver.verify_integrity(gen_id) is False
        decision = evaluate_resume_eligibility(store, active_generation_id=gen_id)
        assert decision.eligible is False
        assert decision.reason == "manifest_corrupt"


def test_f09_mutable_prepare_inputs_and_precommitted_provenance_rejected(
    tmp_path: Path, monkeypatch
):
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
            # Maliciously mutate inputs["upstream_generation_ids"] in place!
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

    # Also verify precommitted generation with mismatched upstream provenance is rejected by worker
    ws_dir2 = tmp_path / "ws2"
    step_dir2 = ws_dir2 / "01_synthesis_ecc"
    step_dir2.mkdir(parents=True)
    store2 = GenerationStore(step_dir2, "synthesis")
    stg2 = store2.prepare_staging("att_pre_1")
    (stg2 / "a.v").write_text("module a; endmodule\n", encoding="utf-8")
    store2.commit_generation("att_pre_1", upstream_generation_ids={"src": "wrong_upstream"})

    req = StepRequest(
        workspace_directory=ws_dir2,
        step="synthesis",
        tool="ecc",
        step_directory="01_synthesis_ecc",
        attempt_id="att_pre_1",
        inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
        design_source=None,
        upstream={},
        final_step=False,
        layout_image=False,
    )
    write_request(req)
    fake_step = SimpleNamespace(
        name="synthesis",
        tool="ecc",
        directory=step_dir2,
        upstream_generation_ids={"src": "u1"},
        log=SimpleNamespace(file=step_dir2 / "step.log"),
        output=SimpleNamespace(
            def_=None, verilog=None, db=None, gds=None, dir=step_dir2 / "output"
        ),
    )
    fake_ws = SimpleNamespace(
        directory=ws_dir2,
        flow=SimpleNamespace(read_only=True, data={"steps": []}),
        pdk=None,
        logger=SimpleNamespace(warning=lambda *_a, **_k: None),
        parameters=SimpleNamespace(path=None, data={}),
    )
    monkeypatch.setattr("chipcompiler.data.load_workspace", lambda **_k: fake_ws)
    monkeypatch.setattr(
        "chipcompiler.engine.step.process._build_requested_step", lambda *_a: fake_step
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.missing_design_data", lambda *_a, **_k: ()
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.write_step_parameter_evidence", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.build_step_response",
        lambda *_a, **_k: _make_response("synthesis", "att_pre_1"),
    )

    class FakeFlow:
        engine_db = SimpleNamespace(engine=object(), initialization_error=None)

        def init_db_engine_for_step(self, _s):
            pass

        def check_step_result(self, workspace_step=None):
            return True

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(step_dir2), "attempt_id": "att_pre_1"},
        res_out,
        lambda: None,
        flow_factory=lambda _w: FakeFlow(),
        tool_runner=lambda **_k: StepReport(
            step_id="synthesis",
            attempt_id="att_pre_1",
            tool_id="ecc",
            status="ok",
            committed_generation_id="att_pre_1",
        ),
    )
    assert ok is False
    assert res_out.get("committed") is False
    assert "upstream provenance" in str(res_out.get("error", ""))


def test_f10_foreign_nested_runtime_identity_and_dangling_effective_stop(
    tmp_path: Path, monkeypatch
):
    # Probe 1: Foreign runtime_identity.invocation_id rejected by sanitizer
    foreign_rt = {
        "attempt_id": "att_1",
        "runtime_identity": {"invocation_id": "inv_OTHER"},
        "stop_events": [{"event_id": "ev_1", "dispatch_state": "effective", "accepted_seq": 1}],
        "effective_stop_event_id": "ev_1",
    }
    assert (
        _sanitize_termination_record(
            foreign_rt,
            attempt_id="att_1",
            expected_invocation_id="inv_1",
            allow_untagged_attempt=True,
        )
        is None
    )

    # Probe 2: Attempt-matching term referencing a foreign stop event clears effective_stop_event_id
    dangling = {
        "attempt_id": "att_1",
        "invocation_id": "inv_1",
        "stop_events": [
            {
                "event_id": "ev_foreign",
                "attempt_id": "att_OTHER",
                "reason": "user_cancel",
                "dispatch_state": "effective",
                "accepted_seq": 1,
            }
        ],
        "effective_stop_event_id": "ev_foreign",
    }
    clean = _sanitize_termination_record(dangling, attempt_id="att_1")
    assert clean is not None
    assert clean["stop_events"] == []
    assert clean["effective_stop_event_id"] is None

    # Probe 3: Worker succeeds and commits when all 3 foreign termination shapes are present
    ws_dir = tmp_path / "ws_f10"
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    req = StepRequest(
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
    write_request(req)
    fake_step = SimpleNamespace(
        name="synthesis",
        tool="ecc",
        directory=step_dir,
        log=SimpleNamespace(file=step_dir / "step.log"),
        output=SimpleNamespace(def_=None, verilog=None, db=None, gds=None, dir=step_dir / "output"),
    )
    fake_ws = SimpleNamespace(
        directory=ws_dir,
        flow=SimpleNamespace(read_only=True, data={"steps": []}),
        pdk=None,
        logger=SimpleNamespace(warning=lambda *_a, **_k: None),
        parameters=SimpleNamespace(path=None, data={}),
    )
    monkeypatch.setattr("chipcompiler.data.load_workspace", lambda **_k: fake_ws)
    monkeypatch.setattr(
        "chipcompiler.engine.step.process._build_requested_step", lambda *_a: fake_step
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.missing_design_data", lambda *_a, **_k: ()
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.write_step_parameter_evidence", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.build_step_response",
        lambda *_a, **_k: _make_response("synthesis", "att_f10"),
    )

    class FakeFlow:
        engine_db = SimpleNamespace(engine=object(), initialization_error=None)

        def init_db_engine_for_step(self, _s):
            pass

        def check_step_result(self, workspace_step=None):
            return True

    def runner_with_foreign_terms(**_k):
        # Collected child termination with foreign stop event
        record_child_termination(
            {
                "attempt_id": "att_f10",
                "invocation_id": "inv_col",
                "stop_events": [
                    {
                        "event_id": "ev_col_foreign",
                        "attempt_id": "att_other",
                        "dispatch_state": "effective",
                        "accepted_seq": 1,
                    }
                ],
                "effective_stop_event_id": "ev_col_foreign",
            }
        )
        return StepReport(
            step_id="synthesis",
            attempt_id="att_f10",
            tool_id="ecc",
            status="ok",
            invocations=(
                InvocationReport(
                    invocation_id="inv_1",
                    attempt_id="att_f10",
                    step_id="synthesis",
                    tool_id="ecc",
                    tool_version="1.0",
                    raw_returncode=0,
                    signal_number=None,
                    signal_name=None,
                    timed_out=False,
                    duration_sec=0.01,
                    stdout_log_path=step_dir / "stdout.log",
                    stderr_log_path=step_dir / "stderr.log",
                    termination_record_path=step_dir / "term.json",
                    termination_record={
                        "attempt_id": "att_f10",
                        "runtime_identity": {"invocation_id": "inv_FOREIGN"},
                        "stop_events": [
                            {"event_id": "ev_rt", "dispatch_state": "effective", "accepted_seq": 1}
                        ],
                        "effective_stop_event_id": "ev_rt",
                    },
                    tool_result=None,
                    tool_result_status="not_expected",
                    raw_crash_fact=None,
                    repro_manifest_path=None,
                ),
            ),
            child_terminations=(
                {
                    "attempt_id": "att_f10",
                    "invocation_id": "inv_raw",
                    "stop_events": [
                        {
                            "event_id": "ev_raw_foreign",
                            "attempt_id": "att_OTHER",
                            "dispatch_state": "effective",
                            "accepted_seq": 1,
                        }
                    ],
                    "effective_stop_event_id": "ev_raw_foreign",
                },
            ),
        )

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(step_dir), "attempt_id": "att_f10"},
        res_out,
        lambda: None,
        flow_factory=lambda _w: FakeFlow(),
        tool_runner=runner_with_foreign_terms,
    )
    assert ok is True, res_out
    assert res_out.get("committed") is True


def test_f11_implicit_timeout_preserves_causal_order_and_blocked_remaining_steps():
    # Effective user_cancel at seq 5 vs dispatched job_timeout at seq 10, with timed_out=True
    # omitting top-level accepted_seq -> MUST resolve operation.cancelled (not wall_timeout)
    obs = _attach_d5_arbitration(
        {},
        attempt_id="att_f11",
        returncode=-9,
        step_committed=False,
        child_terminations=[
            {
                "attempt_id": "att_f11",
                "invocation_id": "inv_1",
                "timed_out": True,
                "effective_stop_event_id": "ev_timeout",
                "stop_events": [
                    {
                        "event_id": "ev_cancel",
                        "reason": "user_cancel",
                        "accepted_seq": 5,
                        "dispatch_state": "effective",
                    },
                    {
                        "event_id": "ev_timeout",
                        "reason": "job_timeout",
                        "accepted_seq": 10,
                        "dispatch_state": "sent",
                    },
                ],
            }
        ],
    )
    assert obs["arbitration"]["primary_code"] == "operation.cancelled"
    assert obs["arbitration"]["effective_stop_event_id"] == "ev_cancel"
    assert "resource.wall_timeout" in obs["arbitration"]["secondary_codes"]

    # blocked_remaining_steps outranks sent in _merge_stop_events regardless of input order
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


def test_f12_generic_structured_crash_does_not_mask_confirmed_signal_or_oom(tmp_path: Path):
    for generic_code in ("step.killed", "tool.unclassified_failure"):
        generic_err = {
            "code": generic_code,
            "kind": FailureKind.TOOL_CRASH.value,
            "message": "generic crash",
            "confidence": "unknown",
        }
        # Confirmed native SIGSEGV (-11) MUST outrank generic crash origin
        segv = step_failure(
            FailureKind.TOOL_CRASH,
            "worker exited with code -11",
            log_file=None,
            workspace_dir=tmp_path,
            resource_observation={"raw_returncode": -11},
            structured_error=generic_err,
        )
        assert segv.get("code") == "tool.segfault"
        assert segv["kind"] == FailureKind.TOOL_CRASH.value
        assert segv.get("confidence") == "confirmed"
        assert segv.get("facts", {}).get("suppressed_structured_code") == generic_code

        # Confirmed exclusive-domain OOM (-9) MUST outrank generic crash origin
        oom = step_failure(
            FailureKind.TOOL_CRASH,
            "worker exited with code -9",
            log_file=None,
            workspace_dir=tmp_path,
            resource_observation={
                "raw_returncode": -9,
                "oom_kill_delta": 1,
                "resource_domain_exclusive": True,
                "evidence_complete": True,
            },
            structured_error=generic_err,
        )
        assert oom.get("code") == "resource.oom_killed"
        assert oom["kind"] == FailureKind.TOOL_CRASH.value
        assert oom.get("confidence") == "confirmed"
        assert oom.get("facts", {}).get("suppressed_structured_code") == generic_code


def test_f17_data_layer_zero_engine_imports_and_built_on_recovers_from_dir_mirror(tmp_path: Path):
    # Static AST guard: NO module under chipcompiler/data/ may import chipcompiler.engine
    data_root = Path(__file__).resolve().parents[2] / "chipcompiler" / "data"
    violations: list[str] = []
    for py_file in sorted(data_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "chipcompiler.engine" or alias.name.startswith(
                        "chipcompiler.engine."
                    ):
                        violations.append(f"{py_file}: import {alias.name}")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (
                    node.module == "chipcompiler.engine"
                    or node.module.startswith("chipcompiler.engine.")
                )
            ):
                violations.append(f"{py_file}: from {node.module}")
    assert violations == []

    # _built_on recovers cleanly when rsp.json mirror is replaced with a directory!
    step_dir = tmp_path / "02_placement_ecc"
    step_dir.mkdir()
    store = GenerationStore(step_dir, "placement")
    stg = store.prepare_staging("att_p1")
    write_response(stg, _make_response("placement", "att_p1"))
    store.commit_generation("att_p1")
    (step_dir / "rsp.json").mkdir()  # Directory where mirror rsp.json would be!
    assert _built_on(step_dir, {"01_synthesis_ecc"}) is False
