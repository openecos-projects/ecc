"""Round-12 native filesystem, race, provenance, rollback, and arbitration hardening tests."""

from __future__ import annotations

import json
import shutil
import sys
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chipcompiler.data import EccStep, OriginDesign, StateEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument
from chipcompiler.data.flow.ledger import save_ledger
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    load_request,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.messages import StepInputs
from chipcompiler.data.handshake.readiness import input_design_states
from chipcompiler.data.handshake.request import _link
from chipcompiler.data.handshake.stale import stale_steps
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.step.generation_lock import open_dir_nofollow
from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.data.step.generation_verify import verify_artifact_entry_file
from chipcompiler.data.step.results import (
    persist_step_results,
    synchronize_step_generation_pointers,
)
from chipcompiler.data.types import DesignState
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.reconcile import classify_workspace
from chipcompiler.engine.rerun import run_only, selected_step_names
from chipcompiler.engine.step.managed import InvocationSpec, ProcessManagedToolRunner
from chipcompiler.engine.step.process import _attach_d5_arbitration, run_step_worker
from chipcompiler.engine.storage.generations import GenerationCommitError, GenerationStore
from chipcompiler.tools.ecc_sizer.subflow import SizerSubFlow
from chipcompiler.tools.protocol import StepReport


def _rsp(
    step: str,
    attempt_id: str,
    *,
    design_states: frozenset[DesignState] = frozenset(),
    design_source: UpstreamResponse | None = None,
) -> StepResponse:
    return StepResponse(
        step=step,
        tool="ecc",
        attempt_id=attempt_id,
        status=ResponseStatus.SUCCESS,
        design=DesignFiles(),
        design_states=design_states,
        outputs={},
        design_source=design_source,
        upstream={},
        warnings=frozenset(),
    )


class _FakeFlow:
    engine_db = SimpleNamespace(engine=object(), initialization_error=None, close=lambda: None)

    def init_db_engine_for_step(self, _s):
        pass

    def check_step_result(self, workspace_step=None):
        return True


def _patch_worker(monkeypatch, ws_dir: Path, step_dir: Path, step_obj: Any, att: str, name: str):
    fake_ws = SimpleNamespace(
        directory=ws_dir,
        flow=SimpleNamespace(
            read_only=True,
            steps=lambda: [
                {"name": "synthesis", "tool": "yosys", "directory": "01_synthesis_yosys"},
                {"name": name, "tool": "ecc", "directory": step_dir.name},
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
        lambda *_a, **_k: _rsp(name, att),
    )


@pytest.mark.parametrize("raw_rc", [-4, -6, -7, -8, -11])
def test_r11_01_fatal_child_termination_blocks_publication_and_d5_success(
    tmp_path: Path, monkeypatch, raw_rc: int
):
    ws_dir = tmp_path / f"ws_sig_{-raw_rc}"
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    att = f"att_sig_{-raw_rc}"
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
    _patch_worker(monkeypatch, ws_dir, step_dir, step, att, "synthesis")

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(step_dir), "attempt_id": att},
        res_out,
        lambda: None,
        flow_factory=lambda _w: _FakeFlow(),
        tool_runner=lambda **_k: StepReport(
            step_id="synthesis",
            attempt_id=att,
            tool_id="ecc",
            status="ok",
            child_terminations=(
                {
                    "attempt_id": att,
                    "invocation_id": "inv_1",
                    "tool_id": "ecc",
                    "raw_returncode": raw_rc,
                    "signal_number": -raw_rc,
                    "tool_result_status": "ok",
                },
            ),
        ),
    )
    assert ok is False
    assert res_out.get("committed") is False
    obs = _attach_d5_arbitration(
        {},
        attempt_id=att,
        returncode=0,
        step_committed=bool(res_out.get("committed")),
        child_terminations=res_out.get("child_terminations"),
    )
    assert obs["arbitration"]["job_status"] == "failed"
    assert obs["arbitration"]["publish_allowed"] is False


def test_r11_02_dir_fd_identity_fencing_and_embedded_symlink_rejection(tmp_path: Path, monkeypatch):
    # 1. Embedded symlink inside base_dir rejected by open_dir_nofollow
    real_dir = tmp_path / "real"
    (real_dir / "sub").mkdir(parents=True)
    sym_link = tmp_path / "sym_base"
    sym_link.symlink_to(real_dir)
    with pytest.raises(WorkspaceError) as exc_emb:
        open_dir_nofollow(sym_link / "sub", (), create=False)
    assert exc_emb.value.code == "artifact.symlink_forbidden"

    # 2. Replacing .staging with symlink after prepare_staging redirects nothing
    step_dir = tmp_path / "01_step"
    step_dir.mkdir()
    store = GenerationStore(step_dir, "synthesis")
    stg_x = store.prepare_staging("att_X")
    alt_dir = tmp_path / "alt_target"
    (alt_dir / "att_X").mkdir(parents=True)
    shutil.rmtree(step_dir / ".staging")
    (step_dir / ".staging").symlink_to(alt_dir)
    with pytest.raises(GenerationCommitError) as exc_stg:
        write_staged_bytes_nofollow(stg_x, ("out.v",), b"payload", error_cls=GenerationCommitError)
    assert exc_stg.value.code == "artifact.symlink_forbidden"
    assert list((alt_dir / "att_X").iterdir()) == []

    # 3. Replacing .generations with a different real dir after lock acquisition aborts commit!
    step_dir2 = tmp_path / "02_step"
    step_dir2.mkdir()
    store2 = GenerationStore(step_dir2, "synthesis")
    stg_y = store2.prepare_staging("att_Y")
    (stg_y / "a.v").write_text("module y; endmodule\n", encoding="utf-8")
    retired_dir = tmp_path / "retired_generations"
    orig_read_head = store2.read_head
    swapped = {"done": False}

    def swap_on_read_head():
        res = orig_read_head()
        if not swapped["done"]:
            swapped["done"] = True
            store2.generations_root.rename(retired_dir)
            store2.generations_root.mkdir()
        return res

    monkeypatch.setattr(store2, "read_head", swap_on_read_head)
    with pytest.raises(GenerationCommitError) as exc_swap:
        store2.commit_generation("att_Y")
    assert exc_swap.value.code == "workspace.revision_conflict"
    assert not (store2.generations_root / "head.json").exists()

    # 4. Replacing managed-result parent with symlink during child run rejected as invalid!
    step_dir3 = tmp_path / "03_step"
    step_dir3.mkdir()
    store3 = GenerationStore(step_dir3, "synthesis")
    tr_path = store3.tool_result_path("att_M", "pass_1", "inv_1")
    evil_dir = tmp_path / "evil_tr"
    evil_dir.mkdir()
    (evil_dir / "tool-result.v1.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "attempt_id": "att_M",
                "invocation_id": "inv_1",
                "tool_id": "ecc",
                "pass_id": "pass_1",
                "status": "ok",
                "diagnostics": [],
            }
        ),
        encoding="utf-8",
    )
    swap_script = (
        f"import pathlib, shutil; p = pathlib.Path({str(tr_path.parent)!r}); "
        f"shutil.rmtree(p); p.symlink_to(pathlib.Path({str(evil_dir)!r}))"
    )
    spec = InvocationSpec(
        argv=(sys.executable, "-c", swap_script),
        cwd=step_dir3,
        step_id="synthesis",
        step_kind="synthesis",
        capability="synthesis@1",
        tool_id="ecc",
        tool_version="1.0",
        attempt_id="att_M",
        invocation_id="inv_1",
        pass_id="pass_1",
        expects_tool_result_json=True,
        tool_result_path=tr_path,
        quarantine_dir=store3.quarantine_root / "att_M",
    )
    report = ProcessManagedToolRunner().invoke(spec)
    assert report.tool_result_status == "invalid"
    assert report.tool_result is None


def test_r11_03_serialized_request_preserves_committed_generation_binding(tmp_path: Path):
    ws = tmp_path / "ws"
    syn_dir = ws / "01_synthesis_ecc"
    pfp_dir = ws / "02_pre_floorplan_ecc"
    syn_dir.mkdir(parents=True)
    pfp_dir.mkdir(parents=True)

    store = GenerationStore(syn_dir, "synthesis")
    stg = store.prepare_staging("att_A")
    write_response(stg, _rsp("synthesis", "att_A", design_states=frozenset({DesignState.NETLIST})))
    commit = store.commit_generation("att_A")

    link = _link(
        ws,
        {
            "name": "synthesis",
            "tool": "ecc",
            "directory": "01_synthesis_ecc",
            "state": StateEnum.Success.value,
            "active_generation_id": commit.generation_id,
            "manifest_sha256": commit.head.manifest_sha256,
        },
    )
    assert link.require_committed is True
    assert link.manifest_sha256 == commit.head.manifest_sha256

    req = StepRequest(
        workspace_directory=ws,
        step="pre_floorplan",
        tool="ecc",
        step_directory="02_pre_floorplan_ecc",
        attempt_id="att_P",
        inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
        design_source=link,
        upstream={},
        final_step=False,
        layout_image=False,
    )
    write_request(req)
    reloaded = load_request(pfp_dir)
    assert reloaded.design_source == link

    # Mirror with same attempt_id but conflicting ROUTED state MUST NOT be read once Head is lost!
    write_response(
        syn_dir, _rsp("synthesis", "att_A", design_states=frozenset({DesignState.ROUTED}))
    )
    assert input_design_states(reloaded) == frozenset({DesignState.NETLIST})

    # Record downstream response accepting link, then remove upstream Head
    write_response(pfp_dir, _rsp("pre_floorplan", "att_P", design_source=link))
    store.head_path.unlink()
    assert input_design_states(reloaded) == frozenset()
    assert any(
        s.step_directory == "02_pre_floorplan_ecc"
        for s in stale_steps(ws, ["01_synthesis_ecc", "02_pre_floorplan_ecc"])
    )


def test_r11_04_and_r11_05_caller_rollback_concurrent_head_and_fabricated_pointers(
    tmp_path: Path, monkeypatch
):
    ws_dir = tmp_path / "ws"
    (ws_dir / "home").mkdir(parents=True)
    ledger = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "synthesis", "end_step": "synthesis", "skip_steps": []}
        ),
    )
    ledger["steps"][0]["tool"] = "ecc"
    ledger["steps"][0]["directory"] = "01_synthesis_ecc"
    ledger["steps"][0]["resource_observation"] = {"peak_rss_mb": 42}
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir()
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    flow = EngineFlow(ws)
    flow.workspace.flow.path = ws_dir / "home" / "flow.json"
    flow.workspace.flow.data = cast("FlowDocument", ledger)
    assert save_ledger(flow.workspace.flow) is True

    def _steps() -> list[dict[str, Any]]:
        return cast("dict[str, Any]", flow.workspace.flow.data)["steps"]

    # R11-04 #0: Runtime-marker persistence failure (both False and WorkspaceError) restores
    # Unstart state, prior resource_observation, AND root run_id!
    syn_step = EccStep(name="synthesis", tool="ecc", directory=step_dir)
    obs_marker = SimpleNamespace(execution={"run_id": "r1"}, runtime_operation=None)
    monkeypatch.setattr("chipcompiler.utility.json_write", lambda *_a, **_k: False)
    with pytest.raises(RuntimeError, match="failed to persist runtime operation marker"):
        flow.run_step(syn_step, observer=obs_marker)
    assert _steps()[0]["state"] == StateEnum.Unstart.value
    assert _steps()[0].get("resource_observation") == {"peak_rss_mb": 42}
    assert "run_id" not in flow.workspace.flow.data

    def _boom(*_a, **_k):
        raise WorkspaceError("artifact.corrupt_or_stale", "boom", category="concurrency")

    monkeypatch.setattr(flow, "save", _boom)
    with pytest.raises(WorkspaceError):
        flow.run_step(syn_step, observer=obs_marker)
    assert _steps()[0]["state"] == StateEnum.Unstart.value
    assert _steps()[0].get("resource_observation") == {"peak_rss_mb": 42}
    assert "run_id" not in flow.workspace.flow.data
    monkeypatch.undo()

    # R11-04 #1: Sizer subflow callback returning False rolls back ledger AND in-memory stages!
    sizer_step = EccStep(name="synthesis", tool="ecc", directory=step_dir)
    sizer_step.subflow.path = step_dir / "subflow.json"
    sizer_step.subflow.path.write_text(json.dumps({"steps": [{"name": "old"}]}), encoding="utf-8")
    sub = SizerSubFlow(flow.workspace, sizer_step)
    sub.workspace_step.subflow.steps = [{"name": "old"}]
    _steps()[0]["state"] = StateEnum.Success.value
    assert save_ledger(flow.workspace.flow) is True
    monkeypatch.setattr(sub, "save", lambda: False)
    with pytest.raises(RuntimeError, match="Failed to persist"):
        sub.build_sub_flow()
    assert _steps()[0]["state"] == StateEnum.Success.value
    assert sub.workspace_step.subflow.steps == [{"name": "old"}]

    # R11-05 #1: Fabricated complete pointer with NO backing Head rejected on ordinary save_ledger!
    _steps()[0]["active_generation_id"] = "fake_g1"
    _steps()[0]["manifest_sha256"] = "a" * 64
    with pytest.raises(WorkspaceError) as exc_fab:
        save_ledger(flow.workspace.flow)
    assert exc_fab.value.code == "workspace.revision_conflict"
    _steps()[0].pop("active_generation_id", None)
    _steps()[0].pop("manifest_sha256", None)

    # R11-05 #2: Lone active_generation_id with MISSING step dir rejected on ordinary save_ledger!
    _steps().append(
        {
            "name": "pre_floorplan",
            "tool": "ecc",
            "directory": "02_missing_dir",
            "state": StateEnum.Success.value,
            "active_generation_id": "lone_id",
        }
    )
    with pytest.raises(WorkspaceError) as exc_lone:
        save_ledger(flow.workspace.flow)
    assert exc_lone.value.code == "artifact.corrupt_or_stale"
    # R16-04: Failed save_ledger automatically restored in-memory flow.data to committed disk state!
    assert len(_steps()) == 1

    # R11-05 #3: Concurrent Head appearing between synchronize & persist raises revision_conflict!
    records = _steps()
    expected_heads = synchronize_step_generation_pointers(ws_dir, records)
    assert expected_heads["01_synthesis_ecc"] is None
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("att_conc")
    (stg / "net.v").write_text("m", encoding="utf-8")
    store.commit_generation("att_conc")
    with pytest.raises(WorkspaceError) as exc_conc:
        persist_step_results(ws_dir, records, expected_heads=expected_heads)
    assert exc_conc.value.code == "workspace.revision_conflict"


def test_r11_06_skipped_dependency_invalidates_downstream_across_all_selectors(tmp_path: Path):
    ws_dir = tmp_path / "ws_skip"
    (ws_dir / "home").mkdir(parents=True)
    ledger = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "placement", "end_step": "diff_sizing", "skip_steps": []}
        ),
    )
    pl_rec = next(s for s in ledger["steps"] if s["name"] == "placement")
    do_rec = next(s for s in ledger["steps"] if s["name"] == "diff_opt")
    ds_rec = next(s for s in ledger["steps"] if s["name"] == "diff_sizing")

    pl_dir = ws_dir / recorded_step_directory(pl_rec)
    ds_dir = ws_dir / recorded_step_directory(ds_rec)
    pl_dir.mkdir(parents=True)
    ds_dir.mkdir(parents=True)

    pl_store = GenerationStore(pl_dir, "placement")
    s1 = pl_store.prepare_staging("pl_1")
    (s1 / "p.def").write_text("P", encoding="utf-8")
    pl_c = pl_store.commit_generation("pl_1")

    ds_store = GenerationStore(ds_dir, "diff_sizing")
    s2 = ds_store.prepare_staging("ds_1")
    (s2 / "d.def").write_text("D", encoding="utf-8")
    ds_c = ds_store.commit_generation("ds_1", upstream_generation_ids={"diff_opt": "oldopt"})

    pl_rec.update(
        {
            "state": StateEnum.Success.value,
            "active_generation_id": pl_c.generation_id,
            "manifest_sha256": pl_c.head.manifest_sha256,
        }
    )
    do_rec["state"] = StateEnum.Skipped.value
    ds_rec.update(
        {
            "state": StateEnum.Success.value,
            "active_generation_id": ds_c.generation_id,
            "manifest_sha256": ds_c.head.manifest_sha256,
        }
    )
    (ws_dir / "home" / "flow.json").write_text(json.dumps(ledger), encoding="utf-8")
    (ws_dir / "home" / "params.toml").write_text(
        'schema_version = 4\n\n[flow]\nstart = "placement"\nend = "diff_sizing"\n',
        encoding="utf-8",
    )

    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    flow = EngineFlow(ws)
    flow.workspace.flow.path = ws_dir / "home" / "flow.json"
    flow.workspace.flow.data = cast("FlowDocument", ledger)
    assert selected_step_names(flow) == ["diff_sizing"]
    assert selected_step_names(flow, through="diff_sizing") == ["diff_sizing"]
    assert selected_step_names(flow, only="diff_sizing") == ["diff_sizing"]
    assert classify_workspace(ws_dir).outcome == "resume"

    called: list[list[str]] = []
    flow.workspace_steps = [
        cast(
            "Any",
            SimpleNamespace(
                name=r["name"],
                tool=r["tool"],
                directory=ws_dir / recorded_step_directory(r),
                output=SimpleNamespace(dir=ws_dir / recorded_step_directory(r) / "output"),
            ),
        )
        for r in ledger["steps"]
    ]
    flow.run_steps = (  # type: ignore[method-assign]
        lambda *, steps, **_k: (called.append([s.name for s in steps]), True)[1]
    )
    res_only = run_only(flow, "diff_sizing")
    assert res_only.ok is True
    assert res_only.executed == ("diff_sizing",)
    assert called == [["diff_sizing"]]


def test_r11_07_r11_08_precommitted_rsp_mismatch_and_malformed_or_nested_stop_evidence(
    tmp_path: Path, monkeypatch
):
    # R11-07: Precommitted manifest claims synthesis A (matching req A), but rsp.json claims B!
    ws_dir = tmp_path / "ws_r11_07"
    pfp_dir = ws_dir / "02_pre_floorplan_ecc"
    pfp_dir.mkdir(parents=True)
    store = GenerationStore(pfp_dir, "pre_floorplan")
    stg = store.prepare_staging("att_pre_7")
    write_response(
        stg,
        _rsp(
            "pre_floorplan",
            "att_pre_7",
            design_source=UpstreamResponse("01_synthesis_yosys", "B"),
        ),
    )
    store.commit_generation("att_pre_7", upstream_generation_ids={"synthesis": "A"})

    write_request(
        StepRequest(
            workspace_directory=ws_dir,
            step="pre_floorplan",
            tool="ecc",
            step_directory="02_pre_floorplan_ecc",
            attempt_id="att_pre_7",
            inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
            design_source=UpstreamResponse("01_synthesis_yosys", "A"),
            upstream={},
            final_step=False,
            layout_image=False,
        )
    )
    step = EccStep(name="pre_floorplan", tool="ecc", directory=pfp_dir)
    step.log.file = pfp_dir / "step.log"
    _patch_worker(monkeypatch, ws_dir, pfp_dir, step, "att_pre_7", "pre_floorplan")

    res_out: dict = {}
    ok = run_step_worker(
        {"step_directory": str(pfp_dir), "attempt_id": "att_pre_7"},
        res_out,
        lambda: None,
        flow_factory=lambda _w: _FakeFlow(),
        tool_runner=lambda **_k: StepReport(
            step_id="pre_floorplan",
            attempt_id="att_pre_7",
            tool_id="ecc",
            status="ok",
            committed_generation_id="att_pre_7",
            upstream_generation_ids={"synthesis": "A"},
        ),
    )
    assert ok is False
    assert res_out.get("committed") is False

    # R11-08: Malformed non-string effective_stop_event_id=7 AND nested foreign runtime_identity
    # cancel stop event MUST NOT block publication!
    ws_dir2 = tmp_path / "ws_r11_08"
    syn_dir = ws_dir2 / "01_synthesis_ecc"
    syn_dir.mkdir(parents=True)
    write_request(
        StepRequest(
            workspace_directory=ws_dir2,
            step="synthesis",
            tool="ecc",
            step_directory="01_synthesis_ecc",
            attempt_id="att_ok_8",
            inputs=StepInputs(design=DesignFiles(), golden_verilog=None, spef=()),
            design_source=None,
            upstream={},
            final_step=False,
            layout_image=False,
        )
    )
    step2 = EccStep(name="synthesis", tool="ecc", directory=syn_dir)
    step2.log.file = syn_dir / "step.log"
    _patch_worker(monkeypatch, ws_dir2, syn_dir, step2, "att_ok_8", "synthesis")

    res_ok: dict = {}
    ok2 = run_step_worker(
        {"step_directory": str(syn_dir), "attempt_id": "att_ok_8"},
        res_ok,
        lambda: None,
        flow_factory=lambda _w: _FakeFlow(),
        tool_runner=lambda **_k: StepReport(
            step_id="synthesis",
            attempt_id="att_ok_8",
            tool_id="ecc",
            status="ok",
            child_terminations=(
                {
                    "attempt_id": "att_ok_8",
                    "invocation_id": "inv_1",
                    "raw_returncode": 0,
                    "stop_events": [],
                    "effective_stop_event_id": 7,
                },
                {
                    "attempt_id": "att_ok_8",
                    "invocation_id": "inv_2",
                    "raw_returncode": 0,
                    "stop_events": [
                        {
                            "event_id": "ev_nested_foreign",
                            "reason": "user_cancel",
                            "dispatch_state": "effective",
                            "accepted_seq": 1,
                            "runtime_identity": {"attempt_id": "att_FOREIGN"},
                        }
                    ],
                    "effective_stop_event_id": "ev_nested_foreign",
                },
            ),
        ),
    )
    assert ok2 is True, res_ok
    assert res_ok.get("committed") is True


def test_r11_10_stale_registry_cannot_pin_deleted_generation_and_r11_11_streaming_verify(
    tmp_path: Path,
):
    step_dir = tmp_path / "01_step"
    step_dir.mkdir()
    store_a = GenerationStore(step_dir, "synthesis")
    stg1 = store_a.prepare_staging("gen_A1")
    (stg1 / "net.v").write_text("a1", encoding="utf-8")
    store_a.commit_generation("gen_A1")

    # Independent Store B commits gen_A2 and garbage-collects gen_A1
    store_b = GenerationStore(step_dir, "synthesis")
    stg2 = store_b.prepare_staging("gen_A2")
    big_blob = b"X" * (4 * 1024 * 1024)
    (stg2 / "big.bin").write_bytes(big_blob)
    c2 = store_b.commit_generation("gen_A2", previous_active_generation_id="gen_A1")
    deleted, _retained = store_b.collect_garbage()
    assert deleted == ["gen_A1"]

    # R11-10: Stale Store A MUST NOT grant ReaderPin for deleted gen_A1!
    with pytest.raises(WorkspaceError) as exc_pin:
        store_a.pin_registry.acquire_pin("gen_A1", reader_instance_id="reader_stale")
    assert exc_pin.value.code == "workspace.snapshot_expired"

    # R11-11: Digest-only verification streams in O(1) memory (far below 2x file size)!
    big_entry = next(f for f in c2.manifest.files if f.relative_path == "big.bin")
    tracemalloc.start()
    try:
        verify_artifact_entry_file(c2.generation_dir, "gen_A2", big_entry)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2_500_000, f"Streaming verification buffered too much memory: {peak} bytes"
