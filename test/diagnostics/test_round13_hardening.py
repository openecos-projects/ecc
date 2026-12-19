"""Round-13 deterministic regressions for R12-01 through R12-05."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import EccStep, OriginDesign, StateEnum, StepEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument
from chipcompiler.data.flow.ledger import invalidate_step_and_suffix, save_ledger
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    load_request,
    load_verified_response,
    missing_design_data,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.messages import StepInputs
from chipcompiler.data.handshake.request import upstream_responses
from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.data.step.results import (
    persist_step_results,
    synchronize_step_generation_pointers,
)
from chipcompiler.data.types import AnalysisData, DesignState
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.step.managed import (
    InvocationReport,
    InvocationSpec,
    ProcessManagedToolRunner,
)
from chipcompiler.engine.step.process import (
    _attach_d5_arbitration,
    _authoritative_request_upstream,
    run_step_worker,
)
from chipcompiler.engine.storage.generations import GenerationCommitError, GenerationStore
from chipcompiler.tools.ecc import emir
from chipcompiler.tools.ecc.artifact_resolvers import resolve_power_ploc
from chipcompiler.tools.ecc_sizer.subflow import SizerSubFlow
from chipcompiler.tools.protocol import StepReport


def _rsp(
    step: str,
    attempt_id: str,
    *,
    design_states: frozenset[DesignState] = frozenset(),
    outputs: dict[AnalysisData, tuple[Path, ...]] | None = None,
    design_source: UpstreamResponse | None = None,
    upstream: dict[Any, UpstreamResponse] | None = None,
) -> StepResponse:
    return StepResponse(
        step=step,
        tool="ecc",
        attempt_id=attempt_id,
        status=ResponseStatus.SUCCESS,
        design=DesignFiles(),
        design_states=design_states,
        outputs=outputs or {},
        design_source=design_source,
        upstream=upstream or {},
        warnings=frozenset(),
    )


def _commit_step(
    ws_dir: Path,
    step_dir_name: str,
    step_name: str,
    attempt_id: str,
    *,
    design_states: frozenset[DesignState] = frozenset(),
    outputs: dict[AnalysisData, tuple[Path, ...]] | None = None,
    extra_files: dict[tuple[str, ...], bytes] | None = None,
    upstream_gen_ids: dict[str, str] | None = None,
) -> tuple[Path, str]:
    from chipcompiler.data.handshake.files import serialize_response

    step_dir = ws_dir / step_dir_name
    step_dir.mkdir(parents=True, exist_ok=True)
    store = GenerationStore(step_dir, step_name)
    staging = store.prepare_staging(attempt_id)
    rsp = _rsp(step_name, attempt_id, design_states=design_states, outputs=outputs)
    write_staged_bytes_nofollow(staging, ("rsp.json",), serialize_response(rsp).encode("utf-8"))
    for rel_parts, payload in (extra_files or {}).items():
        write_staged_bytes_nofollow(staging, rel_parts, payload)
    committed = store.commit_generation(attempt_id, upstream_generation_ids=upstream_gen_ids)
    write_response(step_dir, rsp)
    return step_dir, committed.head.manifest_sha256


@pytest.mark.parametrize("mode", ["t_then_n", "n_then_t", "n_only", "inv_nested_only"])
def test_r12_01_nested_fatal_exit_survives_dedup_projection_and_d5(
    tmp_path: Path, monkeypatch, mode: str
):
    ws_dir = tmp_path / f"ws_{mode}"
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    att = "A"
    write_request(
        StepRequest(
            workspace_directory=ws_dir,
            step="synthesis",
            tool="ecc",
            step_directory="01_synthesis_ecc",
            attempt_id=att,
            inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
            design_source=None,
            upstream={},
            final_step=False,
            layout_image=False,
        )
    )
    step = EccStep(name="synthesis", tool="ecc", directory=step_dir)
    step.log.file = step_dir / "step.log"
    checker_called = False
    commit_called = False

    class _SpyFlow:
        engine_db = SimpleNamespace(engine=object(), initialization_error=None)

        def init_db_engine_for_step(self, _s):
            pass

        def check_step_result(self, workspace_step=None):
            nonlocal checker_called
            checker_called = True
            return True

    fake_ws = SimpleNamespace(
        directory=ws_dir,
        flow=SimpleNamespace(read_only=True, steps=lambda: [], data={"steps": []}),
        pdk=None,
        logger=SimpleNamespace(warning=lambda *_a, **_k: None),
        parameters=SimpleNamespace(path=None, data={}),
    )
    monkeypatch.setattr("chipcompiler.data.load_workspace", lambda **_k: fake_ws)
    monkeypatch.setattr("chipcompiler.engine.step.process._build_requested_step", lambda *_a: step)
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.missing_design_data", lambda *_a, **_k: ()
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.write_step_parameter_evidence", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "chipcompiler.engine.step.process.build_step_response",
        lambda *_a, **_k: _rsp("synthesis", att),
    )
    orig_commit = GenerationStore.commit_generation

    def _spy_commit(self, *a, **kw):
        nonlocal commit_called
        commit_called = True
        return orig_commit(self, *a, **kw)

    monkeypatch.setattr(GenerationStore, "commit_generation", _spy_commit)

    t = {"attempt_id": att, "invocation_id": "I", "tool_id": "ecc", "tool_result_status": "ok"}
    n = {**t, "observed_exit": {"raw_returncode": -11, "signal_number": 11}}
    term_map: dict[str, tuple[dict[str, Any], ...]] = {
        "t_then_n": (t, n),
        "n_then_t": (n, t),
        "n_only": (n,),
    }
    if mode in term_map:
        report = StepReport(
            step_id="synthesis",
            attempt_id=att,
            tool_id="ecc",
            status="ok",
            child_terminations=term_map[mode],
        )
    else:
        inv = InvocationReport(
            **{
                "attempt_id": att,
                "invocation_id": "I",
                "step_id": "synthesis",
                "tool_id": "ecc",
                "tool_version": "1.0",
                "raw_returncode": None,
                "signal_number": None,
                "signal_name": None,
                "timed_out": False,
                "duration_sec": 0.01,
                "stdout_log_path": step_dir / "o.log",
                "stderr_log_path": step_dir / "e.log",
                "termination_record_path": step_dir / "t.json",
                "termination_record": n,
                "tool_result": None,
                "tool_result_status": "ok",
                "raw_crash_fact": None,
                "repro_manifest_path": None,
            }
        )
        report = StepReport(
            step_id="synthesis", attempt_id=att, tool_id="ecc", status="ok", invocations=(inv,)
        )

    res_out: dict[str, Any] = {}
    ok = run_step_worker(
        {"step_directory": str(step_dir), "attempt_id": att},
        res_out,
        lambda: None,
        flow_factory=lambda _w: _SpyFlow(),
        tool_runner=lambda **_k: report,
    )
    assert ok is False
    assert checker_called is False
    assert commit_called is False
    assert res_out.get("committed") is False
    obs = _attach_d5_arbitration(
        {},
        attempt_id=att,
        returncode=0,
        step_committed=False,
        child_terminations=res_out.get("child_terminations"),
    )
    assert obs["arbitration"]["primary_code"] == "tool.segfault"
    assert obs["arbitration"]["job_status"] == "failed"
    assert obs["arbitration"]["publish_allowed"] is False


def test_r12_02_gc_replacement_after_claim_and_commit_rename_substitution(
    tmp_path: Path, monkeypatch
):
    # 1. Late replacement of .generations right after try_claim_for_deletion("G1")
    step_dir = tmp_path / "01_syn_gc"
    store = GenerationStore(step_dir, "synthesis")
    for gid in ("G1", "G2"):
        stg = store.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), f"module {gid}; endmodule\n".encode())
        store.commit_generation(gid)

    replacement_parent = tmp_path / "replacement_step"
    rep_store = GenerationStore(replacement_parent, "synthesis")
    rep_stg = rep_store.prepare_staging("G1")
    write_staged_bytes_nofollow(rep_stg, ("out.v",), b"module ACTIVE_G1; endmodule\n")
    rep_store.commit_generation("G1")

    orig_claim = store.pin_registry.try_claim_for_deletion
    swapped = False

    def _swap_after_claim(gen_id: str) -> bool:
        nonlocal swapped
        claimed = orig_claim(gen_id)
        if claimed and gen_id == "G1" and not swapped:
            swapped = True
            moved = tmp_path / "moved_old_generations"
            store.generations_root.rename(moved)
            rep_store.generations_root.rename(store.generations_root)
        return claimed

    monkeypatch.setattr(store.pin_registry, "try_claim_for_deletion", _swap_after_claim)
    with pytest.raises(GenerationCommitError) as gc_exc:
        store.collect_garbage()
    assert gc_exc.value.code == "workspace.revision_conflict"
    # Replacement directory's active G1 MUST remain completely intact!
    assert (store.generations_root / "G1" / "out.v").read_text() == "module ACTIVE_G1; endmodule\n"
    rep_head = store.read_head()
    assert rep_head is not None and rep_head.active_generation_id == "G1"

    # 2. Controlled substitution at os.rename boundary during commit_generation
    step_commit = tmp_path / "02_place_commit"
    cstore = GenerationStore(step_commit, "placement")
    stg_p = cstore.prepare_staging("P1")
    write_staged_bytes_nofollow(stg_p, ("out.def",), b"VERSION 5.8;\n")

    forged_parent = tmp_path / "forged_stage"
    forged_store = GenerationStore(forged_parent, "placement")
    forged_stg = forged_store.prepare_staging("P1")
    write_staged_bytes_nofollow(forged_stg, ("out.def",), b"VERSION 5.8;\n")
    forged_commit = forged_store.commit_generation("P1", upstream_generation_ids={"synthesis": "B"})
    forged_gen_dir = forged_commit.generation_dir

    real_rename = os.rename

    def _swap_on_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if src == "P1" and dst == "P1" and dst_dir_fd is not None:
            shutil.copytree(forged_gen_dir, cstore.generations_root / "P1")
            return
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "rename", _swap_on_rename)
    with pytest.raises(GenerationCommitError) as commit_exc:
        cstore.commit_generation("P1", upstream_generation_ids={"synthesis": "A"})
    assert commit_exc.value.code == "workspace.revision_conflict"
    assert cstore.read_head() is None


def test_r12_02_managed_tool_closes_result_dir_fd_on_termination_write_error(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.engine.step.managed as managed_mod

    stg_dir = tmp_path / ".staging" / "att_fd" / "tools" / "p1" / "inv_1"
    stg_dir.mkdir(parents=True)
    result_path = stg_dir / "tool-result.v1.json"
    captured_fds: list[int] = []
    from chipcompiler.data.step import generation_lock as glock

    orig_open_dir = glock.open_dir_nofollow

    def _spy_open_dir(*a, **kw):
        fd = orig_open_dir(*a, **kw)
        captured_fds.append(fd)
        return fd

    monkeypatch.setattr(glock, "open_dir_nofollow", _spy_open_dir)
    monkeypatch.setattr(
        managed_mod,
        "_write_json_atomic",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated disk full")),
    )

    spec = InvocationSpec(
        attempt_id="att_fd",
        invocation_id="inv_1",
        step_id="synthesis",
        step_kind="native",
        capability="synthesis",
        tool_id="ecc",
        tool_version="1.0",
        pass_id="p1",
        argv=(sys.executable, "-c", "pass"),
        cwd=tmp_path,
        env={},
        timeout_sec=10.0,
        tool_result_path=result_path,
        expects_tool_result_json=True,
        quarantine_dir=tmp_path / ".quarantine" / "att_fd",
    )
    with pytest.raises(OSError, match="simulated disk full"):
        ProcessManagedToolRunner().invoke(spec)
    assert len(captured_fds) == 1
    with pytest.raises(OSError) as fd_exc:
        os.fstat(captured_fds[0])
    assert fd_exc.value.errno == errno.EBADF


def test_r12_03_emir_enforces_committed_pdn_binding(tmp_path: Path):
    ws_dir = tmp_path / "ws_emir"
    ws_dir.mkdir()
    pdn_dir, pdn_sha = _commit_step(
        ws_dir,
        "03_post_floorplan_ecc",
        StepEnum.POST_FLOORPLAN.value,
        "D",
        design_states=frozenset({DesignState.PDN}),
        extra_files={("output", "power.ploc"): b"IMMUTABLE_PLOC_D\n"},
    )
    _filler_dir, filler_sha = _commit_step(
        ws_dir,
        "09_filler_ecc",
        StepEnum.FILLER.value,
        "F",
        design_states=frozenset(
            {
                DesignState.NETLIST,
                DesignState.PLACED,
                DesignState.ROUTED,
                DesignState.PDN,
                DesignState.FILLED,
            }
        ),
    )
    pwr_path = ws_dir / "10_power_analysis_ecc" / "output" / "instance_power.tsv"
    _pwr_dir, pwr_sha = _commit_step(
        ws_dir,
        "10_power_analysis_ecc",
        StepEnum.POWER_ANALYSIS.value,
        "W",
        outputs={AnalysisData.POWER: (pwr_path,)},
        extra_files={("output", "instance_power.tsv"): b"inst\t1.0\n"},
    )
    # Create a distinct mutable mirror power.ploc to ensure EMIR reads immutable generation D
    (pdn_dir / "output").mkdir(parents=True, exist_ok=True)
    (pdn_dir / "output" / "power.ploc").write_text("MUTABLE_PLOC\n", encoding="utf-8")

    flow_steps = [
        {
            "name": StepEnum.POST_FLOORPLAN.value,
            "tool": "ecc",
            "directory": "03_post_floorplan_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "D",
            "manifest_sha256": pdn_sha,
        },
        {
            "name": StepEnum.FILLER.value,
            "tool": "ecc",
            "directory": "09_filler_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "F",
            "manifest_sha256": filler_sha,
        },
        {
            "name": StepEnum.POWER_ANALYSIS.value,
            "tool": "ecc",
            "directory": "10_power_analysis_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": "W",
            "manifest_sha256": pwr_sha,
        },
        {
            "name": StepEnum.EMIR.value,
            "tool": "ecc",
            "directory": "11_emir_ecc",
            "state": StateEnum.Unstart.value,
        },
    ]
    ws = Workspace(
        directory=ws_dir,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    ws.flow.data = cast("FlowDocument", {"steps": flow_steps})
    upstream = upstream_responses(ws_dir, flow_steps, 3)
    assert upstream[DesignState.PDN].require_committed is True
    assert upstream[DesignState.PDN].attempt_id == "D"

    emir_dir = ws_dir / "11_emir_ecc"
    emir_dir.mkdir()
    req = StepRequest(
        workspace_directory=ws_dir,
        step=StepEnum.EMIR.value,
        tool="ecc",
        step_directory="11_emir_ecc",
        attempt_id="E1",
        inputs=StepInputs(),
        design_source=UpstreamResponse("09_filler_ecc", "F", filler_sha, require_committed=True),
        upstream=upstream,
        final_step=False,
        layout_image=False,
    )
    write_request(req)
    loaded = load_request(emir_dir)
    step = EccStep(name=StepEnum.EMIR.value, tool="ecc", directory=emir_dir)

    # Happy path: resolves IMMUTABLE generation D, NEVER mutable step dir!
    assert missing_design_data(loaded, step, declared_spef=None) == frozenset()
    resolved_pdn_dir, resolved_pwr = emir._upstream_directories(ws, step)
    assert resolved_pdn_dir == pdn_dir / ".generations" / "D"
    assert resolve_power_ploc(resolved_pdn_dir).read_text() == "IMMUTABLE_PLOC_D\n"
    assert (
        resolved_pwr
        == ws_dir / "10_power_analysis_ecc" / ".generations" / "W" / "output" / "instance_power.tsv"
    )
    assert _authoritative_request_upstream(ws, loaded)["post_floorplan"] == "D"

    # Withdraw D's Head while mutable output/power.ploc remains on disk -> ALL 4 gates fail closed!
    (pdn_dir / ".generations" / "head.json").unlink()
    assert (
        load_verified_response(
            pdn_dir,
            expected_attempt_id="D",
            expected_manifest_sha256=pdn_sha,
            require_success=True,
            require_committed=True,
        )
        is None
    )
    assert DesignState.PDN in missing_design_data(loaded, step, declared_spef=None)
    with pytest.raises(ValueError, match="committed provenance verification"):
        emir._upstream_directories(ws, step)
    with pytest.raises(WorkspaceError) as up_exc:
        _authoritative_request_upstream(ws, loaded)
    assert up_exc.value.code == "artifact.corrupt_or_stale"


def _single_step_ws(ws_dir: Path, **overrides: Any) -> tuple[Workspace, dict[str, Any]]:
    (ws_dir / "home").mkdir(parents=True, exist_ok=True)
    data = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "synthesis", "end_step": "synthesis", "skip_steps": []}
        ),
    )
    syn = data["steps"][0]
    syn.update(overrides)
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast("FlowDocument", data)
    assert save_ledger(ws.flow) is True
    return ws, syn


@pytest.mark.parametrize("initial_state", [StateEnum.Imcomplete.value, StateEnum.Invalid.value])
@pytest.mark.parametrize("marker_mode", ["plain", "execution_marker"])
@pytest.mark.parametrize("fail_mode", ["return_false", "raise_ws_err"])
def test_r12_04_retry_restores_unfinished_terminal_state_on_save_failure(
    tmp_path: Path, monkeypatch, initial_state: str, marker_mode: str, fail_mode: str
):
    ws_dir = tmp_path / f"ws_{initial_state}_{marker_mode}_{fail_mode}"
    ws, syn = _single_step_ws(
        ws_dir,
        state=initial_state,
        runtime="0:01:23",
        failure={"kind": "tool_crash", "message": "previous crash"},
        resource_observation={"peak_rss_mb": 42},
    )
    ef = EngineFlow(ws)
    step = EccStep(name="synthesis", tool=str(syn["tool"]), directory=ws_dir / "01_synthesis")

    def _fail_save():
        if fail_mode == "raise_ws_err":
            raise WorkspaceError("workspace.revision_conflict", "conflict", category="concurrency")
        return False

    monkeypatch.setattr(ef, "save", _fail_save)
    monkeypatch.setattr(ef, "set_state", lambda **_kw: _fail_save())
    observer = (
        SimpleNamespace(execution={"run_id": "run_retry_1", "mode": "full"})
        if marker_mode == "execution_marker"
        else None
    )
    with pytest.raises(WorkspaceError if fail_mode == "raise_ws_err" else RuntimeError):
        ef.run_step(step, observer=observer)
    restored = cast("dict[str, Any] | None", ef.get_step("synthesis", str(syn["tool"])))
    assert restored is not None and restored["state"] == initial_state
    assert restored.get("runtime") == "0:01:23"
    assert restored.get("failure") == {"kind": "tool_crash", "message": "previous crash"}
    assert restored.get("resource_observation") == {"peak_rss_mb": 42}


def test_r12_04_sizer_exception_rollback_and_failed_compensating_persistence(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.flow.ledger as ledger_mod

    # 1. SizerSubFlow restores previous stages when save_ledger raises WorkspaceError
    ws_dir = tmp_path / "ws_sizer"
    ws, step_rec = _single_step_ws(ws_dir)
    sdir = ws_dir / "01_synthesis"
    sdir.mkdir(parents=True, exist_ok=True)
    ws_step = EccStep(name=str(step_rec["name"]), tool=str(step_rec["tool"]), directory=sdir)
    ws_step.subflow.path = sdir / "subflow.json"
    ws_step.subflow.path.write_text(json.dumps({"steps": [{"name": "old"}]}), encoding="utf-8")
    sf = SizerSubFlow(workspace=ws, workspace_step=ws_step)
    ws_step.subflow.steps = [{"name": "old"}]

    def _raise_conflict(_f):
        raise WorkspaceError("workspace.revision_conflict", "boom", category="concurrency")

    monkeypatch.setattr(ledger_mod, "save_ledger", _raise_conflict)
    with pytest.raises(WorkspaceError):
        sf.build_sub_flow()
    assert ws_step.subflow.steps == [{"name": "old"}]
    monkeypatch.undo()
    ws_dir2 = tmp_path / "ws_comp"
    ws2, rec2 = _single_step_ws(ws_dir2, state=StateEnum.Success.value)
    real_save = ledger_mod.save_ledger
    save_calls = iter((True, False))
    monkeypatch.setattr(
        ledger_mod, "save_ledger", lambda f: real_save(f) if next(save_calls) else False
    )
    with pytest.raises(WorkspaceError) as comp_exc:
        invalidate_step_and_suffix(
            ws2.flow, str(rec2["name"]), str(rec2["tool"]), on_locked_commit=lambda: False
        )
    assert comp_exc.value.code == "workspace.revision_conflict"
    assert (
        json.loads((ws_dir2 / "home" / "flow.json").read_text())["steps"][0]["state"] == "Unstart"
    )
    assert cast("dict[str, Any]", ws2.flow.data)["steps"][0]["state"] == "Unstart"

    # 3. Pathless empty-flow callback returning False returns False
    empty_flow = SimpleNamespace(path=None, data={"steps": []})
    assert not invalidate_step_and_suffix(empty_flow, "x", "ecc", on_locked_commit=lambda: False)
    assert invalidate_step_and_suffix(empty_flow, "x", "ecc", on_locked_commit=lambda: True) is True


def test_r12_05_writer_generation_and_multistep_concurrent_head_advancement(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.step.results as results_mod

    # A. Changing only head.writer_generation (2 -> 1) MUST be rejected by persist_step_results
    ws_dir = tmp_path / "ws_wgen"
    (ws_dir / "home").mkdir(parents=True)
    s1_dir = ws_dir / "01_synthesis_ecc"
    store1 = GenerationStore(s1_dir, "synthesis")
    for gid in ("G1", "G2"):
        stg = store1.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("net.v",), f"module {gid}; endmodule\n".encode())
        store1.commit_generation(gid)
    head_path = s1_dir / ".generations" / "head.json"
    head_doc = json.loads(head_path.read_text())
    assert head_doc["writer_generation"] == 2
    records = [
        {"name": "synthesis", "tool": "ecc", "directory": "01_synthesis_ecc", "state": "Success"}
    ]
    observed = synchronize_step_generation_pointers(ws_dir, records)
    assert observed["01_synthesis_ecc"] == ("G2", head_doc["manifest_sha256"], 2)
    head_doc["writer_generation"] = 1
    head_path.write_text(json.dumps(head_doc))
    with pytest.raises(WorkspaceError) as wgen_exc:
        persist_step_results(ws_dir, records, expected_heads=observed)
    assert wgen_exc.value.code == "workspace.revision_conflict"

    # B. Multi-step concurrent advancement of step 1 (G2 -> G3) while step 2 persists
    ws_dir2 = tmp_path / "ws_multi"
    (ws_dir2 / "home").mkdir(parents=True)
    d1, d2 = ws_dir2 / "01_synthesis_ecc", ws_dir2 / "02_placement_ecc"
    st1, st2 = GenerationStore(d1, "synthesis"), GenerationStore(d2, "placement")
    for gid in ("G1", "G2"):
        stg = st1.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("a.v",), gid.encode())
        st1.commit_generation(gid)
    stg_p = st2.prepare_staging("P1")
    write_staged_bytes_nofollow(stg_p, ("b.def",), b"P1")
    st2.commit_generation("P1")

    ws_multi = Workspace(directory=ws_dir2, design=OriginDesign(name="gcd", top_module="gcd"))
    ws_multi.flow.path = ws_dir2 / "home" / "flow.json"
    multi_steps = [
        {"name": "synthesis", "tool": "ecc", "directory": "01_synthesis_ecc", "state": "Success"},
        {"name": "placement", "tool": "ecc", "directory": "02_placement_ecc", "state": "Success"},
    ]
    ws_multi.flow.data = cast("FlowDocument", {"steps": multi_steps})
    flow = ws_multi.flow

    real_write = results_mod.write_text_atomic
    advanced = False

    def _advance_step1_during_step2(target: Path, text: str) -> None:
        nonlocal advanced
        if target == d2 / "state.json" and not advanced:
            advanced = True
            stg_g3 = st1.prepare_staging("G3")
            write_staged_bytes_nofollow(stg_g3, ("a.v",), b"G3")
            st1.commit_generation("G3")
        real_write(target, text)

    monkeypatch.setattr(results_mod, "write_text_atomic", _advance_step1_during_step2)
    with pytest.raises(WorkspaceError) as multi_exc:
        save_ledger(flow)
    assert multi_exc.value.code == "workspace.revision_conflict"
    assert not (ws_dir2 / "home" / "flow.json").exists()
    assert not (d1 / "state.json").exists() and not (d2 / "state.json").exists()
    h1 = st1.read_head()
    assert h1 is not None and h1.active_generation_id == "G3"

    # C. Deterministic cross-thread concurrency (R13-12): coordinate real interleaving and refresh
    # stale pointer before final persistence so outcome is schedule-independent.
    monkeypatch.undo()
    errors: list[Exception] = []
    first_committed = threading.Event()
    allow_final = threading.Event()

    def _bg_commit() -> None:
        try:
            for idx in range(4, 7):
                if idx == 6:
                    allow_final.wait(timeout=10)
                gid = f"G{idx}"
                s = st1.prepare_staging(gid)
                write_staged_bytes_nofollow(s, ("a.v",), gid.encode())
                st1.commit_generation(gid)
                if idx == 4:
                    first_committed.set()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    flow_steps_list = cast("list[dict[str, Any]]", cast("dict[str, Any]", flow.data)["steps"])
    t_bg = threading.Thread(target=_bg_commit)
    t_bg.start()
    assert first_committed.wait(timeout=10)
    for _ in range(3):
        flow_steps_list[0].pop("active_generation_id", None)
        flow_steps_list[0].pop("manifest_sha256", None)
        assert save_ledger(flow) is True
    allow_final.set()
    t_bg.join(timeout=15)
    assert not t_bg.is_alive() and errors == []
    flow_steps_list[0].pop("active_generation_id", None)
    flow_steps_list[0].pop("manifest_sha256", None)
    assert save_ledger(flow) is True
    final_head = st1.read_head()
    assert final_head is not None and final_head.active_generation_id == "G6"
    final_flow = json.loads((ws_dir2 / "home" / "flow.json").read_text())
    assert final_flow["steps"][0]["active_generation_id"] == "G6"
