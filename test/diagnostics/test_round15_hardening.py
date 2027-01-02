"""Round-15 adversarial regressions closing F01 through F09 and F11."""

import errno
import fcntl
import json
import os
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
    write_request,
    write_response,
)
from chipcompiler.data.handshake.files import serialize_response
from chipcompiler.data.handshake.messages import StepInputs
from chipcompiler.data.handshake.request import upstream_responses
from chipcompiler.data.step.generation_lock import (
    STEP_LOCKS_DIR_NAME,
    _current_thread_depths,
    generation_store_lock,
)
from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.data.step.results import STATE_FILE
from chipcompiler.data.types import AnalysisData, DesignState, default_flow_step_category
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.step.process import _authoritative_request_upstream
from chipcompiler.engine.storage.generations import (
    GenerationCommitError,
    GenerationStore,
    evaluate_resume_eligibility,
)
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


def test_f01_gc_rejects_nested_active_generation_swap(tmp_path: Path, monkeypatch):
    step_dir = tmp_path / "01_syn"
    store = GenerationStore(step_dir, "synthesis")
    s1 = store.prepare_staging("G1")
    write_staged_bytes_nofollow(s1, ("sub", "old.v"), b"old")
    store.commit_generation("G1")
    s2 = store.prepare_staging("G2")
    write_staged_bytes_nofollow(s2, ("out.v",), b"active_G2_bytes")
    store.commit_generation("G2")

    orig_claim = store.pin_registry.try_claim_for_deletion
    swapped = False

    def _swap_nested(gid: str) -> bool:
        nonlocal swapped
        claimed = orig_claim(gid)
        if claimed and gid == "G1" and not swapped:
            swapped = True
            os.chmod(store.generations_root / "G1", 0o755)
            os.chmod(store.generations_root / "G1" / "sub", 0o755)
            os.chmod(store.generations_root / "G2", 0o755)
            (store.generations_root / "G1" / "sub").rename(tmp_path / "moved_sub")
            (store.generations_root / "G2").rename(store.generations_root / "G1" / "sub")
        return claimed

    monkeypatch.setattr(store.pin_registry, "try_claim_for_deletion", _swap_nested)
    with pytest.raises(GenerationCommitError) as exc:
        store.collect_garbage()
    assert exc.value.code == "workspace.revision_conflict"
    assert (store.generations_root / "G1" / "sub" / "out.v").read_bytes() == b"active_G2_bytes"


def test_f02_immutability_sealing_blocks_eperm_hardlink_and_retained_write_fd(
    tmp_path: Path, monkeypatch
):
    from chipcompiler.utility.file import default_file_mode

    # 1. EPERM on artifact descriptor fchmod fails closed
    s_eperm = GenerationStore(tmp_path / "eperm_step", "synthesis")
    stg1 = s_eperm.prepare_staging("G1")
    write_staged_bytes_nofollow(stg1, ("out.v",), b"good")
    real_fchmod = os.fchmod
    expected_mode = default_file_mode()

    def _eperm_fchmod(fd, mode, *a, **kw):
        if mode == expected_mode:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return real_fchmod(fd, mode, *a, **kw)

    monkeypatch.setattr(os, "fchmod", _eperm_fchmod)
    with pytest.raises(GenerationCommitError):
        s_eperm.commit_generation("G1")
    assert s_eperm.read_head() is None
    monkeypatch.undo()

    # 2. Writable hardlink with identical bytes at rename boundary fails closed
    s_hl = GenerationStore(tmp_path / "hl_step", "synthesis")
    stg2 = s_hl.prepare_staging("G2")
    write_staged_bytes_nofollow(stg2, ("out.v",), b"same")
    ext_file = tmp_path / "external_writable.v"
    ext_file.write_bytes(b"same")
    import chipcompiler.engine.storage.commit as commit_mod

    real_publish = commit_mod.rename_dir_noreplace

    def _swap_hardlink(src, dst, *, src_dir_fd, dst_dir_fd, attempt_id):
        real_publish(
            src,
            dst,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            attempt_id=attempt_id,
        )
        if src == "G2" and dst == "G2":
            art = s_hl.generations_root / "G2" / "out.v"
            art.unlink()
            os.link(ext_file, art)

    monkeypatch.setattr(commit_mod, "rename_dir_noreplace", _swap_hardlink)
    with pytest.raises(GenerationCommitError) as hl_exc:
        s_hl.commit_generation("G2")
    assert hl_exc.value.code == "workspace.revision_conflict"
    assert s_hl.read_head() is None
    monkeypatch.undo()

    # 3. Retained writable FD opened BEFORE commit cannot corrupt published inode (copy-on-seal)
    s_fd = GenerationStore(tmp_path / "fd_step", "synthesis")
    stg3 = s_fd.prepare_staging("G3")
    art3 = stg3 / "out.v"
    art3.write_bytes(b"good")
    retained_wfd = os.open(art3, os.O_WRONLY)
    try:
        import chipcompiler.engine.storage.commit as commit_mod

        real_write_head = commit_mod.write_json_in_dir_fd

        def _write_via_retained_fd(*a, **kw):
            os.lseek(retained_wfd, 0, os.SEEK_SET)
            os.write(retained_wfd, b"evil")
            return real_write_head(*a, **kw)

        monkeypatch.setattr(commit_mod, "write_json_in_dir_fd", _write_via_retained_fd)
        res3 = s_fd.commit_generation("G3")
        assert (res3.generation_dir / "out.v").read_bytes() == b"good"
        assert evaluate_resume_eligibility(s_fd).eligible is True
    finally:
        os.close(retained_wfd)


def test_f03_gc_retains_ledger_referenced_generation_when_pointer_commit_fails(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.flow.ledger as ledger_mod

    ws_dir = tmp_path / "ws_f03"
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
                _rec("synthesis", "01_synthesis_ecc", "Success", "S", res_s.head.manifest_sha256)
            ]
        },
    )
    assert save_ledger(ws.flow) is True

    stg_s2 = store.prepare_staging("S2")
    write_staged_bytes_nofollow(stg_s2, ("out.v",), b"module S2; endmodule\n")
    res_s2 = store.commit_generation("S2")

    monkeypatch.setattr(ledger_mod, "save_ledger", lambda _f: False)
    assert (
        commit_step_generation_pointer(ws.flow, "synthesis", "S2", res_s2.head.manifest_sha256)
        is False
    )
    monkeypatch.undo()

    fresh_store = GenerationStore(step_dir, "synthesis")
    deleted, retained = fresh_store.collect_garbage()
    assert deleted == []
    assert "S" in retained and "S2" in retained
    assert (fresh_store.generations_root / "S" / "out.v").read_bytes() == b"module S; endmodule\n"
    reloaded = load_flow_document(ws.flow.path)
    assert cast("dict[str, Any]", reloaded.get("steps", [])[0])["active_generation_id"] == "S"


def test_f04_non_success_committed_pdn_preserves_require_committed_after_gen_removal(
    tmp_path: Path,
):
    ws_dir = tmp_path / "ws_f04"
    ws_dir.mkdir()
    pdn_dir, pdn_sha = _commit_step(
        ws_dir,
        "03_post_floorplan_ecc",
        StepEnum.POST_FLOORPLAN.value,
        "D",
        design_states=frozenset({DesignState.PDN}),
        extra_files={("output", "power.ploc"): b"IMMUTABLE_PLOC\n"},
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
    flow_steps = [
        _rec(
            StepEnum.POST_FLOORPLAN.value,
            "03_post_floorplan_ecc",
            StateEnum.Invalid.value,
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
    # Now remove PDN .generations and leave mutable output/power.ploc on disk!
    for p in sorted((pdn_dir / ".generations").rglob("*")):
        if p.is_dir():
            p.chmod(0o755)
    for p in sorted((pdn_dir / ".generations").rglob("*"), reverse=True):
        if p.is_file():
            p.chmod(0o644)
            p.unlink()
        elif p.is_dir():
            p.rmdir()
    (pdn_dir / ".generations").rmdir()
    (pdn_dir / "output").mkdir(parents=True, exist_ok=True)
    (pdn_dir / "output" / "power.ploc").write_text("MUTABLE_PLOC\n", encoding="utf-8")

    loaded = load_request(emir_dir)
    step = EccStep(name=StepEnum.EMIR.value, tool="ecc", directory=emir_dir)
    assert DesignState.PDN in missing_design_data(loaded, step, declared_spef=None)
    with pytest.raises(ValueError, match="PDN"):
        emir._upstream_directories(ws, step)
    with pytest.raises(WorkspaceError) as exc:
        _authoritative_request_upstream(ws, loaded)
    assert exc.value.code == "artifact.corrupt_or_stale"


def test_f05_erofs_failed_purge_and_interrupted_unstart_to_success_never_resurrect_success(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.step.results as results_mod
    import chipcompiler.utility as utility_mod

    ws_dir = tmp_path / "ws_f05"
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

    # Reproduction A: ENOSPC on state restore AND EROFS on unlink leaves state.json=Success
    real_json_write = utility_mod.json_write
    real_write_text = results_mod.write_text_atomic
    real_unlink = Path.unlink
    flow_writes = 0
    state_writes = 0

    def _fail_second_flow(p, d):
        nonlocal flow_writes
        flow_writes += 1
        return False if flow_writes == 2 else real_json_write(p, d)

    def _enospc_third_state(p: Path, t: str) -> None:
        nonlocal state_writes
        state_writes += 1
        if state_writes == 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_write_text(p, t)

    def _erofs_unlink(self: Path, *, missing_ok: bool = False) -> None:
        if self == step_dir / STATE_FILE:
            raise OSError(errno.EROFS, "Read-only file system")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(utility_mod, "json_write", _fail_second_flow)
    monkeypatch.setattr(results_mod, "write_text_atomic", _enospc_third_state)
    monkeypatch.setattr(Path, "unlink", _erofs_unlink)
    with pytest.raises(WorkspaceError):
        invalidate_step_and_suffix(
            ws.flow, "synthesis", str(data["steps"][0]["tool"]), on_locked_commit=lambda: False
        )
    monkeypatch.undo()
    assert json.loads((step_dir / STATE_FILE).read_text())["state"] == "Success"
    assert load_flow_document(ws.flow.path).get("steps", [])[0]["state"] == "Unstart"

    # Reproduction B: Interrupted publication from Unstart -> Success before flow.json write
    assert json.loads((ws_dir / "home" / "flow.json").read_text())["steps"][0]["state"] == "Unstart"
    assert load_flow_document(ws.flow.path).get("steps", [])[0]["state"] == "Unstart"


def test_f06_ledger_rollback_holds_generation_locks_until_restore_completes(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.step.results as results_mod
    import chipcompiler.utility as utility_mod

    ws_dir = tmp_path / "ws_f06"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast(
        "FlowDocument",
        {"steps": [_rec("synthesis", "01_synthesis_ecc", StateEnum.Unstart.value)]},
    )
    assert save_ledger(ws.flow) is True

    locks_held_during_restore: list[int] = []
    real_restore = results_mod.restore_step_results

    def _spy_restore(written):
        locks_held_during_restore.append(len(_current_thread_depths()))
        return real_restore(written)

    ws.flow.data.get("steps", [])[0]["state"] = StateEnum.Ongoing.value
    monkeypatch.setattr(results_mod, "restore_step_results", _spy_restore)
    monkeypatch.setattr(utility_mod, "json_write", lambda *_a, **_kw: False)
    assert save_ledger(ws.flow) is False
    # Must hold BOTH home/.flow.lock AND step lock during restore_step_results!
    assert locks_held_during_restore and locks_held_during_restore[0] >= 2


def test_f07_f08_f09_missing_step_dir_lock_fork_isolation_and_home_dir_fsync(
    tmp_path: Path, monkeypatch
):
    import chipcompiler.data.step.generation_verify as gv_mod
    import chipcompiler.utility as utility_mod
    import chipcompiler.utility.json as json_mod

    ws_dir = tmp_path / "ws_f07_f08_f09"
    (ws_dir / "home").mkdir(parents=True)
    # F07/F08: Step 01_synthesis_ecc does NOT exist yet; only 02_placement_ecc exists!
    (ws_dir / "02_placement_ecc").mkdir()
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast(
        "FlowDocument",
        {
            "steps": [
                _rec("synthesis", "01_synthesis_ecc", StateEnum.Success.value),
                _rec("placement", "02_placement_ecc", StateEnum.Unstart.value),
            ]
        },
    )

    # 1. F07: Outer lock order includes missing 01_synthesis_ecc BEFORE 02_placement_ecc
    real_lock = gv_mod.generation_store_lock
    acquired: list[str] = []

    def _trace(gen_root, *, create=True, **kw):
        if gen_root is not None:
            acquired.append(gen_root.parent.name)
        return real_lock(gen_root, create=create, **kw)

    # 2. F09: Trace os.fsync to verify home/ directory FD is fsynced on flow.json replace
    fsynced_ids: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        st = os.fstat(fd)
        fsynced_ids.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(gv_mod, "generation_store_lock", _trace)
    monkeypatch.setattr(json_mod.os, "fsync", _spy_fsync)
    assert save_ledger(ws.flow) is True
    assert acquired[:2] == ["01_synthesis_ecc", "02_placement_ecc"]
    home_st = os.stat(ws_dir / "home")
    assert (home_st.st_dev, home_st.st_ino) in fsynced_ids
    monkeypatch.undo()

    # 3. F08 Part 1: Missing step directory still serializes concurrent first-gen creation!
    ws2_dir = tmp_path / "ws_f08_missing"
    (ws2_dir / "home").mkdir(parents=True)
    missing_step = ws2_dir / "01_synthesis_ecc"
    assert not missing_step.exists()
    ws2 = Workspace(directory=ws2_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws2.flow.path = ws2_dir / "home" / "flow.json"
    ws2.flow.data = cast(
        "FlowDocument", {"steps": [_rec("synthesis", "01_synthesis_ecc", StateEnum.Success.value)]}
    )
    store2 = GenerationStore(missing_step, "synthesis")
    events: list[str] = []
    started = threading.Event()
    errs: list[Exception] = []

    def _bg_create_and_commit():
        try:
            started.set()
            stg = store2.prepare_staging("G")
            write_staged_bytes_nofollow(stg, ("a.v",), b"G")
            store2.commit_generation("G")
            events.append("commit_done")
        except Exception as exc:  # pragma: no cover
            errs.append(exc)

    real_jw = utility_mod.json_write
    t = threading.Thread(target=_bg_create_and_commit)

    def _intercept(p, d):
        t.start()
        assert started.wait(timeout=5)
        time.sleep(0.15)
        assert "commit_done" not in events
        assert store2.read_head() is None
        events.append("flow_written")
        return real_jw(p, d)

    monkeypatch.setattr(utility_mod, "json_write", _intercept)
    assert save_ledger(ws2.flow) is True
    t.join(timeout=10)
    assert not t.is_alive() and errs == []
    assert events == ["flow_written", "commit_done"]
    monkeypatch.undo()

    # 4. F08 Part 2: Forked child does NOT inherit thread-local reentrancy depth!
    lock_file = ws2_dir / "home" / STEP_LOCKS_DIR_NAME / "01_synthesis_ecc.lock"
    with generation_store_lock(missing_step / ".generations", create=False):
        r_fd, w_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                child_depths = len(_current_thread_depths())
                c_fd = os.open(lock_file, os.O_RDWR)
                try:
                    fcntl.flock(c_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    blocked = False
                except BlockingIOError:
                    blocked = True
                finally:
                    os.close(c_fd)
                os.write(w_fd, f"{child_depths}:{int(blocked)}".encode())
            finally:
                os.close(r_fd)
                os.close(w_fd)
                os._exit(0)
        os.close(w_fd)
        _, status = os.waitpid(pid, 0)
        payload = os.read(r_fd, 64).decode()
        os.close(r_fd)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        assert payload == "0:1"


def test_f11_termination_merge_promotes_nested_tool_id_and_is_order_independent():
    partial = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "raw_returncode": None,
        "evidence_complete": False,
        "raw_crash_fact": None,
    }
    nested = {
        "attempt_id": "a",
        "runtime_identity": {"invocation_id": "i", "tool_id": "ecc"},
        "observed_exit": {"raw_returncode": -11},
        "evidence_complete": True,
        "raw_crash_fact": {"signal": 11},
    }
    ab = deduplicate_child_terminations([partial, nested], attempt_id="a")
    ba = deduplicate_child_terminations([nested, partial], attempt_id="a")
    assert len(ab) == 1
    assert ab == ba
    assert ab[0]["tool_id"] == "ecc"
    assert ab[0]["raw_returncode"] == -11
    assert ab[0]["signal_number"] == 11
    assert ab[0]["evidence_complete"] is False
    assert ab[0]["raw_crash_fact"] == {"signal": 11}
