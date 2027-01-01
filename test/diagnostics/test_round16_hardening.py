"""Round-16 adversarial regressions closing R15-01 through R15-06 and R15-08."""

import errno
import fcntl
import itertools
import json
import os
import stat
from pathlib import Path
from typing import Any, cast

import pytest

from chipcompiler.data import OriginDesign, StateEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument, load_flow_document
from chipcompiler.data.flow.ledger import (
    commit_step_generation_pointer,
    save_ledger,
    set_flow_state,
)
from chipcompiler.data.step.generation_lock import (
    STEP_LOCKS_DIR_NAME,
    _current_thread_depths,
    cross_process_file_lock,
    generation_store_lock,
)
from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.data.step.results import STATE_FILE
from chipcompiler.data.types import default_flow_step_category
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.storage.generations import (
    GenerationCommitError,
    GenerationStore,
    evaluate_resume_eligibility,
)
from chipcompiler.tools.protocol import deduplicate_child_terminations


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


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


def test_r15_01_gc_suspends_when_protected_generation_relocated_before_enumeration(
    tmp_path: Path,
):
    """R15-01: Moving ledger/uncertain generation S into retired D/sub BEFORE GC enumeration
    must suspend GC and preserve S intact.
    """
    ws_dir = tmp_path / "ws_r15_01"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    store = GenerationStore(step_dir, "synthesis")

    for gid, content in (("D", b"retired_D"), ("S", b"ledger_S_bytes"), ("S2", b"head_S2")):
        stg = store.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), content)
        res = store.commit_generation(gid, keep_uncertain_for_ledger=(gid == "S2"))
        if gid == "S":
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
                            res.head.manifest_sha256,
                        )
                    ]
                },
            )
            assert save_ledger(ws.flow) is True

    # Relocate protected S underneath retired D/sub BEFORE fresh GC enumeration
    os.chmod(store.generations_root / "S", 0o755)
    os.chmod(store.generations_root / "D", 0o755)
    (store.generations_root / "S").rename(store.generations_root / "D" / "sub")

    fresh_store = GenerationStore(step_dir, "synthesis")
    deleted, retained = fresh_store.collect_garbage()
    assert deleted == []
    assert "D" in retained and "S2" in retained
    assert (fresh_store.generations_root / "D" / "sub" / "out.v").read_bytes() == b"ledger_S_bytes"


def test_r15_01_gc_quarantine_blocks_pre_snapshot_active_artifact_substitution(
    tmp_path: Path, monkeypatch
):
    """R15-01: Substituting an active artifact into retired candidate D right before deletion
    must abort GC and restore D without deleting the active artifact.
    """
    step_dir = tmp_path / "01_syn_sub"
    store = GenerationStore(step_dir, "synthesis")
    stg_d = store.prepare_staging("D")
    write_staged_bytes_nofollow(stg_d, ("out.v",), b"old_D")
    store.commit_generation("D")
    stg_s = store.prepare_staging("S")
    write_staged_bytes_nofollow(stg_s, ("out.v",), b"active_S")
    store.commit_generation("S")

    orig_claim = store.pin_registry.try_claim_for_deletion
    injected = False

    def _substitute_active_file(gid: str) -> bool:
        nonlocal injected
        claimed = orig_claim(gid)
        if claimed and gid == "D" and not injected:
            injected = True
            os.chmod(store.generations_root / "D", 0o755)
            d_file = store.generations_root / "D" / "out.v"
            d_file.unlink()
            os.link(store.generations_root / "S" / "out.v", d_file)
        return claimed

    monkeypatch.setattr(store.pin_registry, "try_claim_for_deletion", _substitute_active_file)
    with pytest.raises(GenerationCommitError) as exc:
        store.collect_garbage()
    assert exc.value.code == "workspace.revision_conflict"
    assert (store.generations_root / "S" / "out.v").read_bytes() == b"active_S"
    assert (store.generations_root / "D" / "out.v").exists()


def test_r15_02_copy_on_seal_blocks_same_uid_concurrent_write_and_fchmods_before_fsync(
    tmp_path: Path, monkeypatch
):
    """R15-02: Temp publication inodes (artifacts & manifest) are born 0o000 inside an isolated
    0o700 assembly dir so same-UID concurrent O_WRONLY fails with EACCES, and fchmod(0o444)
    runs strictly BEFORE file fsync.
    """
    import chipcompiler.engine.storage.seal as seal_mod
    from chipcompiler.utility.file import default_file_mode

    step_dir = tmp_path / "01_syn_r1502"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("S3")
    write_staged_bytes_nofollow(stg, ("out.v",), b"good_bytes")
    expected_mode = default_file_mode()

    events: list[tuple[str, int]] = []
    eacces_seen: list[str] = []
    real_open = seal_mod.os.open
    real_fchmod = seal_mod.os.fchmod
    real_fsync = seal_mod.os.fsync

    def _probe_open(path, flags, mode=0o777, *, dir_fd=None):
        o_tmpfile = getattr(os, "O_TMPFILE", 0)
        if o_tmpfile and (flags & o_tmpfile) == o_tmpfile:
            # Force fallback path here to assert 0o000 sibling EACCES explicitly (O_TMPFILE
            # anonymous isolation is tested separately in test_round17_hardening.py).
            raise OSError(errno.EOPNOTSUPP, "test fallback")
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if (
            isinstance(path, str)
            and (flags & os.O_CREAT)
            and path in {"out.v", "artifact-manifest.v1.json"}
            and dir_fd is not None
        ):
            assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o000
            if not _is_root():
                with pytest.raises(PermissionError) as pe:
                    real_open(path, os.O_WRONLY, dir_fd=dir_fd)
                assert pe.value.errno == errno.EACCES
            eacces_seen.append(path)
        return fd

    def _trace_fchmod(fd: int, mode: int) -> None:
        if mode == expected_mode:
            st = os.fstat(fd)
            events.append(("fchmod_file", st.st_ino))
        real_fchmod(fd, mode)

    def _trace_fsync(fd: int) -> None:
        st = os.fstat(fd)
        events.append(("fsync", st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(seal_mod.os, "open", _probe_open)
    monkeypatch.setattr(seal_mod.os, "fchmod", _trace_fchmod)
    monkeypatch.setattr(seal_mod.os, "fsync", _trace_fsync)

    res = store.commit_generation("S3")
    monkeypatch.undo()

    # Both artifact AND manifest temp files rejected same-UID concurrent O_WRONLY with EACCES!
    assert len(eacces_seen) >= 2
    assert any("out.v" in p for p in eacces_seen)
    assert any("artifact-manifest.v1.json" in p for p in eacces_seen)

    # Every fchmod(target_mode) on a sealed file inode MUST precede that inode's fsync!
    fchmod_inos = {ino for kind, ino in events if kind == "fchmod_file"}
    assert len(fchmod_inos) >= 2
    for target_ino in fchmod_inos:
        ino_ops = [kind for kind, ino in events if ino == target_ino]
        assert ino_ops == ["fchmod_file", "fsync"], f"Wrong barrier order: {ino_ops}"

    assert (res.generation_dir / "out.v").read_bytes() == b"good_bytes"
    assert evaluate_resume_eligibility(store).eligible is True


@pytest.mark.parametrize(
    "corrupt_ledger",
    [
        '{"steps": [null]}',
        '{"steps": {"synthesis": {"active_generation_id": "S"}}}',
        '{"schema_version": 2, "steps": [{}]}',
        (
            '{"steps": [{"name": "synthesis", "directory": "01_synthesis_ecc",'
            ' "active_generation_id": "S"}]}'
        ),
        '{"schema_version": 99, "steps": []}',
        "{}",
    ],
)
def test_r15_03_gc_suspends_on_structurally_corrupt_ledger_documents(
    tmp_path: Path, corrupt_ledger: str
):
    """R15-03: Any structurally malformed or incomplete-pointer ledger suspends GC."""
    ws_dir = tmp_path / "ws_r15_03"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    store = GenerationStore(step_dir, "synthesis")

    for gid in ("S", "S2"):
        stg = store.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), gid.encode())
        store.commit_generation(gid)

    (ws_dir / "home" / "flow.json").write_text(corrupt_ledger, encoding="utf-8")
    fresh_store = GenerationStore(step_dir, "synthesis")
    deleted, retained = fresh_store.collect_garbage()
    assert deleted == []
    assert set(retained) == {"S", "S2"}
    assert (fresh_store.generations_root / "S" / "out.v").read_bytes() == b"S"


def test_r15_04_uncertain_marker_cleanup_eio_retains_committed_memory_and_markers(
    tmp_path: Path, monkeypatch
):
    """R15-04: EIO during post-commit .uncertain enumeration must preserve committed memory,
    durable ledger, and unresolved uncertainty markers.
    """
    import chipcompiler.data.flow.ledger as ledger_mod

    ws_dir = tmp_path / "ws_r15_04"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    store = GenerationStore(step_dir, "synthesis")

    stg_s = store.prepare_staging("S")
    write_staged_bytes_nofollow(stg_s, ("out.v",), b"S")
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
    write_staged_bytes_nofollow(stg_s2, ("out.v",), b"S2")
    res_s2 = store.commit_generation("S2", keep_uncertain_for_ledger=True)

    real_listdir = ledger_mod.os.listdir

    def _eio_on_uncertain_fd(target="."):
        if isinstance(target, int):
            raise OSError(errno.EIO, "simulated marker listdir I/O error")
        return real_listdir(target)

    monkeypatch.setattr(ledger_mod.os, "listdir", _eio_on_uncertain_fd)
    assert (
        commit_step_generation_pointer(ws.flow, "synthesis", "S2", res_s2.head.manifest_sha256)
        is True
    )
    monkeypatch.undo()

    assert cast("dict[str, Any]", ws.flow.data.get("steps", [])[0])["active_generation_id"] == "S2"
    reloaded = load_flow_document(ws.flow.path)
    assert cast("dict[str, Any]", reloaded.get("steps", [])[0])["active_generation_id"] == "S2"
    assert (store.generations_root / ".uncertain" / "S.json").is_file()
    assert (store.generations_root / ".uncertain" / "S2.json").is_file()


def test_r15_05_forked_child_normal_context_unwind_preserves_parent_flock(tmp_path: Path):
    """R15-05: Forked child unwinding inherited generation_store_lock AND cross_process_file_lock
    normally must NEVER unlock the parent's active kernel flock.
    """
    ws_dir = tmp_path / "ws_r15_05"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    gen_lock_file = ws_dir / "home" / STEP_LOCKS_DIR_NAME / "01_synthesis_ecc.lock"
    flow_lock_file = ws_dir / "home" / ".flow.lock"

    def _is_blocked(lock_path: Path) -> bool:
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    r_fd, w_fd = os.pipe()
    in_child = False
    depths_inside = -1
    blocked_gen_before = False
    blocked_flow_before = False
    with (
        cross_process_file_lock(ws_dir / "home", ".flow.lock"),
        generation_store_lock(step_dir / ".generations", create=False),
    ):
        pid = os.fork()
        if pid == 0:
            in_child = True
            # Child exits BOTH inherited context managers NORMALLY (not os._exit inside with!)
            depths_inside = len(_current_thread_depths())
            blocked_gen_before = _is_blocked(gen_lock_file)
            blocked_flow_before = _is_blocked(flow_lock_file)
        else:
            os.close(w_fd)
            _, status = os.waitpid(pid, 0)
            report = os.read(r_fd, 128).decode()
            os.close(r_fd)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
            assert report == "0:1:1:1:1:0", f"Unexpected fork lock report: {report}"
            # Parent is STILL inside critical section; probe from a second child confirms locked!
            r2, w2 = os.pipe()
            pid2 = os.fork()
            if pid2 == 0:
                os.close(r2)
                b_gen = int(_is_blocked(gen_lock_file))
                b_flow = int(_is_blocked(flow_lock_file))
                os.write(w2, f"{b_gen}:{b_flow}".encode())
                os.close(w2)
                os._exit(0)
            os.close(w2)
            _, st2 = os.waitpid(pid2, 0)
            rep2 = os.read(r2, 32).decode()
            os.close(r2)
            assert os.WIFEXITED(st2) and os.WEXITSTATUS(st2) == 0
            assert rep2 == "1:1"

    if in_child:
        # We are now AFTER normal __exit__ of BOTH inherited lock context managers in child!
        blocked_gen_after = _is_blocked(gen_lock_file)
        blocked_flow_after = _is_blocked(flow_lock_file)
        depths_after = len(_current_thread_depths())
        os.close(r_fd)
        os.write(
            w_fd,
            f"{depths_inside}:{int(blocked_gen_before)}:{int(blocked_flow_before)}:"
            f"{int(blocked_gen_after)}:{int(blocked_flow_after)}:{depths_after}".encode(),
        )
        os.close(w_fd)
        os._exit(0)

    # After parent exits normally, locks are cleanly released!
    assert _is_blocked(gen_lock_file) is False
    assert _is_blocked(flow_lock_file) is False


@pytest.mark.parametrize("failure_dir", ["step", "home"])
@pytest.mark.parametrize("eio_mode", ["once", "persistent"])
def test_r15_06_post_replace_dir_fsync_eio_reconciles_both_projections_and_surfaces_uncertain(
    tmp_path: Path, monkeypatch, failure_dir: str, eio_mode: str
):
    """R15-06: Step-dir or home-dir fsync EIO after atomic replace must reconcile BOTH
    raw flow.json and state.json back to Ongoing and raise explicit uncertain-commit error.
    """
    import chipcompiler.utility.file as file_mod
    import chipcompiler.utility.json as json_mod

    persistent_eio = eio_mode == "persistent"
    ws_dir = tmp_path / f"ws_r15_06_{failure_dir}_{eio_mode}"
    (ws_dir / "home").mkdir(parents=True)
    data = cast(
        "dict[str, Any]",
        build_dynamic_flow_data(
            {"start_step": "synthesis", "end_step": "synthesis", "skip_steps": []}
        ),
    )
    step_dir = ws_dir / str(data["steps"][0]["directory"])
    step_dir.mkdir(parents=True)
    data["steps"][0]["state"] = StateEnum.Ongoing.value

    ws = Workspace(directory=ws_dir, design=OriginDesign(name="gcd", top_module="gcd"))
    ws.flow.path = ws_dir / "home" / "flow.json"
    ws.flow.data = cast("FlowDocument", data)
    assert save_ledger(ws.flow) is True

    target_dir = step_dir if failure_dir == "step" else (ws_dir / "home")
    target_st = os.stat(target_dir)
    target_id = (target_st.st_dev, target_st.st_ino)
    real_fsync = os.fsync
    fired = False

    def _inject_dir_eio(fd: int) -> None:
        nonlocal fired
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == target_id and (persistent_eio or not fired):
            fired = True
            raise OSError(errno.EIO, f"simulated {failure_dir} dir fsync EIO")
        real_fsync(fd)

    tool = str(data["steps"][0]["tool"])
    monkeypatch.setattr(file_mod.os, "fsync", _inject_dir_eio)
    monkeypatch.setattr(json_mod.os, "fsync", _inject_dir_eio)
    with pytest.raises(WorkspaceError) as exc:
        set_flow_state(ws.flow, "synthesis", tool, StateEnum.Success)
    monkeypatch.undo()

    assert exc.value.code == "workspace.revision_conflict"
    assert exc.value.details.get("commit_uncertain") is True
    # ALL FOUR views (raw flow.json, state.json, reloaded document, in-memory) MUST agree!
    raw_flow = json.loads((ws_dir / "home" / "flow.json").read_text(encoding="utf-8"))
    raw_state = json.loads((step_dir / STATE_FILE).read_text(encoding="utf-8"))
    reloaded = load_flow_document(ws.flow.path)
    assert raw_flow["steps"][0]["state"] == StateEnum.Ongoing.value
    assert raw_state["state"] == StateEnum.Ongoing.value
    assert reloaded.get("steps", [])[0]["state"] == StateEnum.Ongoing.value
    assert ws.flow.data.get("steps", [])[0]["state"] == StateEnum.Ongoing.value


def test_r15_08_termination_merge_commutative_across_absent_null_empty_and_permutations():
    """R15-08: Absent vs null/empty fields (raw_crash_fact, stop_events, nested runtime_identity)
    must merge identically across all pairwise and 3-record permutations.
    """
    base: dict[str, Any] = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "raw_returncode": -11,
        "runtime_identity": {"invocation_id": "i", "tool_id": "ecc"},
    }
    variants: list[dict[str, Any]] = [
        {**base, "raw_crash_fact": None},
        {**base, "stop_events": []},
        {
            **base,
            "runtime_identity": {"invocation_id": "i", "tool_id": "ecc", "pid": None},
        },
        {**base, "timed_out": False, "evidence_complete": None, "tool_result_status": ""},
    ]
    for variant in variants:
        ab = deduplicate_child_terminations([base, variant], attempt_id="a")
        ba = deduplicate_child_terminations([variant, base], attempt_id="a")
        assert ab == ba
        assert len(ab) == 1
        assert "raw_crash_fact" not in ab[0]
        assert "stop_events" not in ab[0]
        assert "pid" not in ab[0].get("runtime_identity", {})

    # 3-record 6-permutation commutativity + associativity check
    rec_a = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "raw_crash_fact": None,
        "stop_events": [],
        "runtime_identity": {"invocation_id": "i", "pid": None},
    }
    rec_b = {
        "attempt_id": "a",
        "invocation_id": "i",
        "runtime_identity": {"invocation_id": "i", "tool_id": "ecc", "host": "h1"},
        "observed_exit": {"raw_returncode": -11},
        "evidence_complete": True,
        "stop_events": [{"event_id": "e1", "dispatch_state": "sent", "reason": None}],
    }
    rec_c = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "evidence_complete": False,
        "raw_crash_fact": {"signal": 11, "extra": None},
        "stop_events": [
            {
                "event_id": "e1",
                "dispatch_state": "effective",
                "reason": "user_cancel",
                "accepted_seq": 3,
            }
        ],
    }
    perms = [
        deduplicate_child_terminations(list(order), attempt_id="a")
        for order in itertools.permutations([rec_a, rec_b, rec_c])
    ]
    for result in perms[1:]:
        assert result == perms[0]
    merged = perms[0][0]
    assert merged["raw_returncode"] == -11
    assert merged["signal_number"] == 11
    assert merged["evidence_complete"] is False
    assert merged["raw_crash_fact"] == {"signal": 11}
    assert merged["runtime_identity"] == {"host": "h1", "invocation_id": "i", "tool_id": "ecc"}
    assert merged["stop_events"] == [
        {
            "accepted_seq": 3,
            "dispatch_state": "effective",
            "event_id": "e1",
            "reason": "user_cancel",
        }
    ]
