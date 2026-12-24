"""Round-14 deterministic regressions for R13-01 through R13-09, R13-11, and R13-13."""

import errno
import multiprocessing
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

from chipcompiler.data import EccStep, OriginDesign, StateEnum, StepEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument, load_flow_document
from chipcompiler.data.flow.ledger import (
    commit_step_generation_pointer,
    invalidate_step_and_suffix,
    save_ledger,
)
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    load_request,
    missing_design_data,
    power_source,
    write_request,
    write_response,
)
from chipcompiler.data.handshake.files import serialize_response
from chipcompiler.data.handshake.messages import StepInputs
from chipcompiler.data.handshake.request import upstream_responses
from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.data.step.results import (
    persist_step_results,
    synchronize_step_generation_pointers,
)
from chipcompiler.data.types import AnalysisData, DesignState, default_flow_step_category
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.step.managed import InvocationSpec, ProcessManagedToolRunner
from chipcompiler.engine.step.process import _authoritative_request_upstream
from chipcompiler.engine.storage.generations import GenerationCommitError, GenerationStore
from chipcompiler.tools.ecc import emir
from chipcompiler.tools.protocol import deduplicate_child_terminations


def _rec(
    name: str, directory: str, state: str, gen: str | None = None, sha: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": name,
        "tool": "ecc",
        "category": default_flow_step_category(name).value,
        "directory": directory,
        "state": state,
    }
    if gen is not None and sha is not None:
        out["active_generation_id"] = gen
        out["manifest_sha256"] = sha
    return out


def _commit_step(
    ws_dir: Path,
    dir_name: str,
    step_name: str,
    gen_id: str,
    *,
    design_states: frozenset[DesignState] = frozenset(),
    outputs: dict[AnalysisData, tuple[Path, ...]] | None = None,
    extra_files: dict[tuple[str, ...], bytes] | None = None,
) -> tuple[Path, str]:
    step_dir = ws_dir / dir_name
    store = GenerationStore(step_dir, step_name)
    stg = store.prepare_staging(gen_id)
    rsp = StepResponse(
        step=step_name,
        tool="ecc",
        attempt_id=gen_id,
        status=ResponseStatus.SUCCESS,
        design=DesignFiles(),
        design_states=design_states,
        outputs=outputs or {},
        design_source=None,
        upstream={},
        warnings=frozenset(),
    )
    write_staged_bytes_nofollow(stg, ("rsp.json",), serialize_response(rsp).encode("utf-8"))
    for parts, content in (extra_files or {}).items():
        write_staged_bytes_nofollow(stg, parts, content)
    res = store.commit_generation(gen_id)
    write_response(step_dir, rsp)
    return step_dir, res.head.manifest_sha256


def test_r13_01_gc_rejects_same_dir_generation_swap_during_claim(tmp_path: Path, monkeypatch):
    step_dir = tmp_path / "01_syn"
    store = GenerationStore(step_dir, "synthesis")
    for gid in ("G1", "G2"):
        stg = store.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), f"module {gid}; endmodule\n".encode())
        store.commit_generation(gid)

    replacement = tmp_path / "replacement_g1"
    replacement.mkdir()
    (replacement / "keep.v").write_text("KEEP_REPLACEMENT_BYTES\n", encoding="utf-8")

    orig_claim = store.pin_registry.try_claim_for_deletion
    swapped = False

    def _swap_same_parent(gen_id: str) -> bool:
        nonlocal swapped
        claimed = orig_claim(gen_id)
        if claimed and gen_id == "G1" and not swapped:
            swapped = True
            moved = tmp_path / "old_g1"
            os.chmod(store.generations_root / "G1", 0o755)
            (store.generations_root / "G1").rename(moved)
            replacement.rename(store.generations_root / "G1")
        return claimed

    monkeypatch.setattr(store.pin_registry, "try_claim_for_deletion", _swap_same_parent)
    with pytest.raises(GenerationCommitError) as exc:
        store.collect_garbage()
    assert exc.value.code == "workspace.revision_conflict"
    assert (store.generations_root / "G1" / "keep.v").read_text() == "KEEP_REPLACEMENT_BYTES\n"


def test_r13_02_commit_rejects_late_artifact_mutation_at_rename_boundary(
    tmp_path: Path, monkeypatch
):
    step_dir = tmp_path / "01_syn_r1302"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("G3")
    write_staged_bytes_nofollow(stg, ("out.v",), b"good")

    import chipcompiler.engine.storage.commit as commit_mod

    real_publish = commit_mod.rename_dir_noreplace

    def _tamper_on_publish(src, dst, **kw):
        real_publish(src, dst, **kw)
        if src == "G3" and dst == "G3":
            art = store.generations_root / "G3" / "out.v"
            os.chmod(art, 0o644)
            art.write_bytes(b"late")
            os.chmod(art, 0o444)

    monkeypatch.setattr(commit_mod, "rename_dir_noreplace", _tamper_on_publish)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("G3")
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None


def test_r13_03_uncertain_head_fsync_error_preserves_both_generations_from_gc(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.engine.storage.commit as commit_mod

    ws_dir = tmp_path / "ws_r1303"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    store = GenerationStore(step_dir, "synthesis")
    stg_s = store.prepare_staging("S")
    write_staged_bytes_nofollow(stg_s, ("out.v",), b"module S; endmodule\n")
    res_s = store.commit_generation("S")

    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast(
        "FlowDocument",
        {
            "steps": [
                _rec(
                    "synthesis",
                    "01_synthesis_ecc",
                    StateEnum.Success.value,
                    "S",
                    res_s.head.manifest_sha256,
                )
            ]
        },
    )
    assert save_ledger(ws.flow) is True

    stg_s2 = store.prepare_staging("S2")
    write_staged_bytes_nofollow(stg_s2, ("out.v",), b"module S2; endmodule\n")

    real_fsync = os.fsync
    injected = False

    def _fail_fsync_after_head_replace(fd: int) -> None:
        nonlocal injected
        head_now = store.read_head()
        if not injected and head_now is not None and head_now.active_generation_id == "S2":
            injected = True
            raise OSError(errno.EIO, "simulated dir fsync failure after head replace")
        real_fsync(fd)

    monkeypatch.setattr(commit_mod.os, "fsync", _fail_fsync_after_head_replace)
    with pytest.raises(OSError, match="simulated dir fsync failure"):
        store.commit_generation("S2")
    monkeypatch.undo()

    # Both S and S2 MUST have durable uncertain markers and survive fresh GC!
    uncertain_dir = store.generations_root / ".uncertain"
    assert (uncertain_dir / "S.json").is_file()
    assert (uncertain_dir / "S2.json").is_file()
    fresh_store = GenerationStore(step_dir, "synthesis")
    deleted, retained = fresh_store.collect_garbage()
    assert "S" not in deleted and "S2" not in deleted
    assert "S" in retained and "S2" in retained
    assert (fresh_store.generations_root / "S" / "out.v").read_bytes() == b"module S; endmodule\n"
    assert (fresh_store.generations_root / "S2" / "out.v").read_bytes() == b"module S2; endmodule\n"


def test_r13_04_pre_request_pdn_head_withdrawal_and_unaccepted_newer_head_d2(tmp_path: Path):
    ws_dir = tmp_path / "ws_r1304"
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
    (pdn_dir / "output").mkdir(parents=True, exist_ok=True)
    (pdn_dir / "output" / "power.ploc").write_text("MUTABLE_PLOC\n", encoding="utf-8")

    # Withdraw D's Head BEFORE building the StepRequest!
    (pdn_dir / ".generations" / "head.json").unlink()
    flow_steps = [
        _rec(
            StepEnum.POST_FLOORPLAN.value,
            "03_post_floorplan_ecc",
            StateEnum.Success.value,
            "D",
            pdn_sha,
        ),
        _rec(StepEnum.FILLER.value, "09_filler_ecc", StateEnum.Success.value, "F", filler_sha),
        _rec(
            StepEnum.POWER_ANALYSIS.value,
            "10_power_analysis_ecc",
            StateEnum.Success.value,
            "W",
            pwr_sha,
        ),
        _rec(StepEnum.EMIR.value, "11_emir_ecc", StateEnum.Unstart.value),
    ]
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.data = cast("FlowDocument", {"steps": flow_steps})
    upstream = upstream_responses(ws_dir, flow_steps, 3)
    assert upstream[DesignState.PDN].attempt_id is None
    assert upstream[DesignState.PDN].require_committed is True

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
    assert loaded.upstream[DesignState.PDN].attempt_id is None
    assert loaded.upstream[DesignState.PDN].require_committed is True

    step = EccStep(name=StepEnum.EMIR.value, tool="ecc", directory=emir_dir)
    assert DesignState.PDN in missing_design_data(loaded, step, declared_spef=None)
    with pytest.raises(ValueError, match="PDN"):
        emir._upstream_directories(ws, step)
    with pytest.raises(WorkspaceError) as up_exc:
        _authoritative_request_upstream(ws, loaded)
    assert up_exc.value.code == "artifact.corrupt_or_stale"

    # Now commit an unaccepted newer Head D2: unanswered link MUST STILL reject D2!
    _commit_step(
        ws_dir,
        "03_post_floorplan_ecc",
        StepEnum.POST_FLOORPLAN.value,
        "D2",
        design_states=frozenset({DesignState.PDN}),
        extra_files={("output", "power.ploc"): b"UNACCEPTED_D2\n"},
    )
    assert DesignState.PDN in missing_design_data(loaded, step, declared_spef=None)
    with pytest.raises(ValueError, match="PDN"):
        emir._upstream_directories(ws, step)
    with pytest.raises(WorkspaceError) as up_exc2:
        _authoritative_request_upstream(ws, loaded)
    assert up_exc2.value.code == "artifact.corrupt_or_stale"


def test_r13_05_missing_immutable_power_and_ploc_never_fall_back_to_mutable(tmp_path: Path):
    ws_dir = tmp_path / "ws_r1305"
    ws_dir.mkdir()
    pdn_dir, pdn_sha = _commit_step(
        ws_dir,
        "03_post_floorplan_ecc",
        StepEnum.POST_FLOORPLAN.value,
        "D",
        design_states=frozenset({DesignState.PDN}),
        extra_files={("output", "power.ploc"): b"IMMUTABLE_PLOC\n"},
    )
    pwr_dir = ws_dir / "10_power_analysis_ecc"
    pwr_path = pwr_dir / "output" / "instance_power.tsv"
    _pwr_dir, pwr_sha = _commit_step(
        ws_dir,
        "10_power_analysis_ecc",
        StepEnum.POWER_ANALYSIS.value,
        "W",
        outputs={AnalysisData.POWER: (pwr_path,)},
        extra_files={("output", "instance_power.tsv"): b"inst\t1.0\n"},
    )
    # Create distinct mutable power report and remove the immutable copy inside .generations/W
    pwr_path.parent.mkdir(parents=True, exist_ok=True)
    pwr_path.write_text("inst\t999.0\n", encoding="utf-8")
    imm_pwr = pwr_dir / ".generations" / "W" / "output" / "instance_power.tsv"
    os.chmod(imm_pwr.parent, 0o755)
    imm_pwr.unlink()

    emir_dir = ws_dir / "11_emir_ecc"
    emir_dir.mkdir()
    req = StepRequest(
        workspace_directory=ws_dir,
        step=StepEnum.EMIR.value,
        tool="ecc",
        step_directory="11_emir_ecc",
        attempt_id="E1",
        inputs=StepInputs(),
        design_source=None,
        upstream={
            DesignState.PDN: UpstreamResponse(
                "03_post_floorplan_ecc", "D", pdn_sha, require_committed=True
            ),
            AnalysisData.POWER: UpstreamResponse(
                "10_power_analysis_ecc", "W", pwr_sha, require_committed=True
            ),
        },
        final_step=False,
        layout_image=False,
    )
    write_request(req)
    assert power_source(req) is None
    step = EccStep(name=StepEnum.EMIR.value, tool="ecc", directory=emir_dir)
    assert AnalysisData.POWER in missing_design_data(req, step, declared_spef=None)

    # Also verify missing immutable power.ploc fails closed instead of falling back to mutable ploc
    (pdn_dir / "output").mkdir(parents=True, exist_ok=True)
    (pdn_dir / "output" / "power.ploc").write_text("MUTABLE_PLOC\n", encoding="utf-8")
    imm_ploc = pdn_dir / ".generations" / "D" / "output" / "power.ploc"
    os.chmod(imm_ploc.parent, 0o755)
    imm_ploc.unlink()
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    with pytest.raises(ValueError, match="power.ploc"):
        emir._resolve_ploc_for_step(ws, step, pdn_dir / ".generations" / "D", None)


def test_r13_06_enospc_in_state_restoration_purges_stale_projection(tmp_path: Path, monkeypatch):
    import chipcompiler.data.step.results as results_mod
    import chipcompiler.utility as utility_mod

    ws_dir = tmp_path / "ws_r1306"
    (ws_dir / "home").mkdir(parents=True)
    data = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "synthesis", "end_step": "synthesis", "skip_steps": []}
        ),
    )
    step_dir = ws_dir / str(data["steps"][0]["directory"])
    step_dir.mkdir(parents=True)
    data["steps"][0]["state"] = StateEnum.Success.value
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast("FlowDocument", data)
    assert save_ledger(ws.flow) is True

    real_json_write = utility_mod.json_write
    real_write_text = results_mod.write_text_atomic
    flow_write_calls = 0
    state_write_calls = 0

    def _fail_second_flow_write(path, payload):
        nonlocal flow_write_calls
        flow_write_calls += 1
        if flow_write_calls == 2:
            return False
        return real_json_write(path, payload)

    def _enospc_on_state_restore(path: Path, text: str) -> None:
        nonlocal state_write_calls
        state_write_calls += 1
        # Call 1 = reset Unstart; Call 2 = compensating Success; Call 3 = restore Unstart -> ENOSPC!
        if state_write_calls == 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_write_text(path, text)

    monkeypatch.setattr(utility_mod, "json_write", _fail_second_flow_write)
    monkeypatch.setattr(results_mod, "write_text_atomic", _enospc_on_state_restore)

    with pytest.raises(WorkspaceError) as exc:
        invalidate_step_and_suffix(
            ws.flow,
            "synthesis",
            str(data["steps"][0]["tool"]),
            on_locked_commit=lambda: False,
        )
    assert exc.value.code == "workspace.revision_conflict"
    # In-memory flow, flow.json, AND freshly reloaded document MUST all agree on Unstart!
    assert ws.flow.data.get("steps", [])[0]["state"] == StateEnum.Unstart.value
    assert not (step_dir / "state.json").exists()
    reloaded = load_flow_document(ws.flow.path)
    assert reloaded.get("steps", [])[0]["state"] == StateEnum.Unstart.value


def _mp_save_ledger_worker(ws_dir_str: str, ready_q: Any, err_q: Any) -> None:
    try:
        ws_dir = Path(ws_dir_str)
        ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
        ws.flow.path = ws_dir / "home" / "flow.json"
        ws.flow.data = load_flow_document(ws.flow.path)
        ready_q.put("ready")
        for _ in range(15):
            ws.flow.data = load_flow_document(ws.flow.path)
            save_ledger(ws.flow)
    except Exception as exc:  # pragma: no cover
        err_q.put(repr(exc))


def _mp_commit_pointer_worker(
    ws_dir_str: str, gen_id: str, sha: str, ready_q: Any, err_q: Any
) -> None:
    try:
        ws_dir = Path(ws_dir_str)
        ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
        ws.flow.path = ws_dir / "home" / "flow.json"
        ws.flow.data = load_flow_document(ws.flow.path)
        ready_q.put("ready")
        for _ in range(15):
            ws.flow.data = load_flow_document(ws.flow.path)
            commit_step_generation_pointer(ws.flow, "placement", gen_id, sha)
    except Exception as exc:  # pragma: no cover
        err_q.put(repr(exc))


def test_r13_07_canonical_generation_lock_order_no_cross_process_deadlock(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.step.generation_verify as gv_mod

    ws_dir = tmp_path / "ws_r1307"
    (ws_dir / "home").mkdir(parents=True)
    d1, s1 = _commit_step(ws_dir, "01_synthesis_ecc", "synthesis", "S1")
    d2, s2 = _commit_step(ws_dir, "02_placement_ecc", "placement", "P1")
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast(
        "FlowDocument",
        {
            "steps": [
                _rec("synthesis", "01_synthesis_ecc", StateEnum.Success.value, "S1", s1),
                _rec("placement", "02_placement_ecc", StateEnum.Success.value, "P1", s2),
            ]
        },
    )
    assert save_ledger(ws.flow) is True

    # 1. Verify exact outer lock acquisition order matches canonical sorted order in BOTH paths
    real_lock = gv_mod.generation_store_lock
    acquired_order: list[str] = []

    def _trace_lock(gen_root: Path | None, *, create: bool = True, **kw):
        if gen_root is not None:
            acquired_order.append(gen_root.parent.name)
        return real_lock(gen_root, create=create, **kw)

    monkeypatch.setattr(gv_mod, "generation_store_lock", _trace_lock)
    acquired_order.clear()
    assert save_ledger(ws.flow) is True
    assert acquired_order[:2] == ["01_synthesis_ecc", "02_placement_ecc"]

    acquired_order.clear()
    assert commit_step_generation_pointer(ws.flow, "placement", "P1", s2) is True
    assert acquired_order[:2] == ["01_synthesis_ecc", "02_placement_ecc"]
    monkeypatch.undo()

    # 2. Real two-process concurrent flock stress: zero AB/BA deadlock!
    ctx = multiprocessing.get_context("spawn")
    ready_q = ctx.Queue()
    err_q = ctx.Queue()
    p1 = ctx.Process(target=_mp_save_ledger_worker, args=(str(ws_dir), ready_q, err_q))
    p2 = ctx.Process(target=_mp_commit_pointer_worker, args=(str(ws_dir), "P1", s2, ready_q, err_q))
    p1.start()
    p2.start()
    p1.join(timeout=20)
    p2.join(timeout=20)
    assert not p1.is_alive() and not p2.is_alive()
    assert p1.exitcode == 0 and p2.exitcode == 0
    errs: list[str] = []
    while not err_q.empty():
        errs.append(err_q.get_nowait())
    assert errs == []
    assert d1.is_dir() and d2.is_dir()


def test_r13_08_first_generation_commit_serialized_against_save_ledger(tmp_path: Path, monkeypatch):
    import chipcompiler.utility as utility_mod

    ws_dir = tmp_path / "ws_r1308"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    assert not (step_dir / ".generations").exists()

    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast(
        "FlowDocument",
        {"steps": [_rec("synthesis", "01_synthesis_ecc", StateEnum.Success.value)]},
    )
    store = GenerationStore(step_dir, "synthesis")
    events: list[str] = []
    writer_started = threading.Event()
    commit_err: list[Exception] = []

    def _first_gen_writer() -> None:
        try:
            writer_started.set()
            stg = store.prepare_staging("S")
            write_staged_bytes_nofollow(stg, ("out.v",), b"module S; endmodule\n")
            store.commit_generation("S")
            events.append("commit_done")
        except Exception as exc:  # pragma: no cover
            commit_err.append(exc)

    real_json_write = utility_mod.json_write
    t_writer = threading.Thread(target=_first_gen_writer)

    def _intercept_json_write(path, payload):
        t_writer.start()
        assert writer_started.wait(timeout=5)
        time.sleep(0.15)
        # Because save_ledger holds .generations.lock, first-gen commit MUST still be blocked!
        assert "commit_done" not in events
        assert store.read_head() is None
        events.append("flow_written")
        return real_json_write(path, payload)

    monkeypatch.setattr(utility_mod, "json_write", _intercept_json_write)
    assert save_ledger(ws.flow) is True
    t_writer.join(timeout=10)
    assert not t_writer.is_alive() and commit_err == []
    assert events == ["flow_written", "commit_done"]
    head_s = store.read_head()
    assert head_s is not None and head_s.active_generation_id == "S"


def test_r13_09_persist_step_results_expected_heads_rejects_mutated_stale_record(tmp_path: Path):
    ws_dir = tmp_path / "ws_r1309"
    _d, sha_s = _commit_step(ws_dir, "01_synthesis_ecc", "synthesis", "S")
    records: list[dict[str, object]] = [
        {
            "name": "synthesis",
            "tool": "ecc",
            "directory": "01_synthesis_ecc",
            "state": StateEnum.Success.value,
        }
    ]
    expected_heads = synchronize_step_generation_pointers(ws_dir, records)
    assert records[0]["active_generation_id"] == "S"
    assert records[0]["manifest_sha256"] == sha_s

    # Mutate record pointer to STALE after synchronization while disk Head stays unchanged!
    records[0]["active_generation_id"] = "STALE"
    records[0]["manifest_sha256"] = "b" * 64
    with pytest.raises(WorkspaceError) as exc:
        persist_step_results(ws_dir, records, expected_heads=expected_heads)
    assert exc.value.code == "workspace.revision_conflict"
    assert not (ws_dir / "01_synthesis_ecc" / "state.json").exists()

    # Also reject Success record whose pointer was cleared while Head S exists
    records[0].pop("active_generation_id")
    records[0].pop("manifest_sha256")
    with pytest.raises(WorkspaceError) as exc2:
        persist_step_results(ws_dir, records, expected_heads=expected_heads)
    assert exc2.value.code == "workspace.revision_conflict"


def test_r13_11_managed_runner_closes_pipe_fds_on_set_blocking_error(tmp_path: Path, monkeypatch):
    import chipcompiler.engine.step.managed as managed_mod

    opened_pipes: list[tuple[int, int]] = []
    real_pipe = os.pipe

    def _spy_pipe():
        fds = real_pipe()
        opened_pipes.append(fds)
        return fds

    monkeypatch.setattr(managed_mod.os, "pipe", _spy_pipe)
    monkeypatch.setattr(
        managed_mod.os,
        "set_blocking",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EBADF, "simulated pipe config err")),
    )
    spec = InvocationSpec(
        attempt_id="att_r1311",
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
        tool_result_path=tmp_path / "tool-result.v1.json",
        expects_tool_result_json=False,
        quarantine_dir=tmp_path / ".quarantine" / "att_r1311",
    )
    with pytest.raises(OSError, match="simulated pipe config err"):
        ProcessManagedToolRunner().invoke(spec)
    assert len(opened_pipes) == 1
    for fd in opened_pipes[0]:
        with pytest.raises(OSError) as fd_exc:
            os.fstat(fd)
        assert fd_exc.value.errno == errno.EBADF


def test_r13_13_deduplicate_child_terminations_merges_partial_and_nested_deterministically():
    partial = {
        "attempt_id": "att_1",
        "invocation_id": "inv_1",
        "tool_id": "ecc",
        "raw_returncode": None,
        "signal_number": None,
        "domain_failure_code": "tool.crash",
        "domain_failure_confidence": "medium",
    }
    nested = {
        "attempt_id": "att_1",
        "invocation_id": "inv_1",
        "tool_id": "ecc",
        "raw_returncode": -11,
        "signal_number": 11,
        "tool_result_status": "missing",
    }
    merged_ab = deduplicate_child_terminations([partial, nested], attempt_id="att_1")
    merged_ba = deduplicate_child_terminations([nested, partial], attempt_id="att_1")
    assert merged_ab == merged_ba
    assert len(merged_ab) == 1
    assert merged_ab[0]["raw_returncode"] == -11
    assert merged_ab[0]["signal_number"] == 11
    assert merged_ab[0]["domain_failure_code"] == "tool.crash"
    assert merged_ab[0]["tool_result_status"] == "missing"
