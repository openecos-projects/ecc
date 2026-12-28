"""Round-17 adversarial regressions closing R16-01 through R16-05."""

import errno
import json
import os
import stat
from pathlib import Path
from typing import Any, cast

import pytest

from chipcompiler.data import OriginDesign, StateEnum, Workspace
from chipcompiler.data.flow.build import build_dynamic_flow_data
from chipcompiler.data.flow.document import FlowDocument, load_flow_document
from chipcompiler.data.flow.ledger import save_ledger
from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.data.step.results import STATE_FILE
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.storage.generations import (
    GenerationCommitError,
    GenerationStore,
    evaluate_resume_eligibility,
)
from chipcompiler.tools.protocol import deduplicate_child_terminations


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def test_r16_01_sealed_0555_blocks_retained_fd_move_and_protects_manifestless_or_eio_gc(
    tmp_path: Path, monkeypatch
):
    """R16-01: (a) Committed generation dirs are sealed 0o555 blocking move out of S;
    (b) moving S's artifact into manifestless D before GC suspends GC;
    (c) manifestless uncertain generation suspends GC;
    (d) mid-delete EIO never restores a mutilated D back into .generations/D.
    """
    # (a) 0o555 committed generation blocks moving S/out.v into D via retained dir_fds!
    step_a = tmp_path / "01_syn_a"
    store_a = GenerationStore(step_a, "synthesis")
    for gid, payload in (("D", b"old_D"), ("S", b"active_S")):
        stg = store_a.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), payload)
        store_a.commit_generation(gid)
    s_mode = stat.S_IMODE((store_a.generations_root / "S").lstat().st_mode)
    d_mode = stat.S_IMODE((store_a.generations_root / "D").lstat().st_mode)
    assert (s_mode & 0o222) == 0
    assert (d_mode & 0o222) == 0
    if not _is_root():
        s_fd = os.open(store_a.generations_root / "S", os.O_RDONLY | os.O_DIRECTORY)
        d_fd = os.open(store_a.generations_root / "D", os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(PermissionError) as pe:
                os.rename("out.v", "out.v", src_dir_fd=s_fd, dst_dir_fd=d_fd)
            assert pe.value.errno == errno.EACCES
        finally:
            os.close(s_fd)
            os.close(d_fd)

    # (b) Moving S's artifact into manifestless D BEFORE enumeration suspends GC!
    step_b = tmp_path / "01_syn_b"
    store_b = GenerationStore(step_b, "synthesis")
    stg_s = store_b.prepare_staging("S")
    write_staged_bytes_nofollow(stg_s, ("out.v",), b"protected_S_bytes")
    store_b.commit_generation("S")
    manifestless_d = store_b.generations_root / "D"
    manifestless_d.mkdir()
    os.chmod(store_b.generations_root / "S", 0o755)
    (store_b.generations_root / "S" / "out.v").rename(manifestless_d / "out.v")
    deleted_b, retained_b = GenerationStore(step_b, "synthesis").collect_garbage()
    assert deleted_b == []
    assert set(retained_b) == {"D", "S"}
    assert (manifestless_d / "out.v").read_bytes() == b"protected_S_bytes"

    # (c) Manifestless generation protected by COMMIT_UNCERTAIN suspends GC!
    step_c = tmp_path / "01_syn_c"
    store_c = GenerationStore(step_c, "synthesis")
    for gid in ("D", "S"):
        stg = store_c.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), gid.encode())
        store_c.commit_generation(gid)
    (store_c.generations_root / "U_bare").mkdir()
    store_c.pin_registry.mark_commit_uncertain("U_bare")
    deleted_c, retained_c = GenerationStore(step_c, "synthesis").collect_garbage()
    assert deleted_c == []
    assert "D" in retained_c and "S" in retained_c and "U_bare" in retained_c

    # (d) Mid-delete EIO on second unlink NEVER restores partially deleted D back to .generations/D!
    import chipcompiler.data.step.generation_tree as tree_mod

    step_d = tmp_path / "01_syn_d"
    store_d = GenerationStore(step_d, "synthesis")
    stg_d = store_d.prepare_staging("D")
    write_staged_bytes_nofollow(stg_d, ("a.v",), b"a")
    write_staged_bytes_nofollow(stg_d, ("b.v",), b"b")
    store_d.commit_generation("D")
    stg_s2 = store_d.prepare_staging("S")
    write_staged_bytes_nofollow(stg_s2, ("a.v",), b"s")
    store_d.commit_generation("S")

    real_unlink = tree_mod.os.unlink
    unlink_count = 0

    def _eio_on_second_unlink(path, *, dir_fd=None):
        nonlocal unlink_count
        unlink_count += 1
        if unlink_count == 2:
            raise OSError(errno.EIO, "simulated second unlink EIO")
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(tree_mod.os, "unlink", _eio_on_second_unlink)
    with pytest.raises(OSError, match="simulated second unlink EIO"):
        store_d.collect_garbage()
    monkeypatch.undo()
    assert not (store_d.generations_root / "D").exists()
    assert (store_d.generations_root / "S" / "a.v").read_bytes() == b"s"


def test_r16_02_otmpfile_isolation_foreign_assembly_protection_and_mkdir_failure(
    tmp_path: Path, monkeypatch
):
    """R16-02: (a) Native O_TMPFILE leaves zero visible .seal.* temp files during sealing;
    (b) Moving prior active generation into .seal.<uuid> before cleanup preserves it and aborts;
    (c) Failed exclusive mkdir of assembly wrapper never deletes a pre-existing directory.
    """
    import chipcompiler.engine.storage.commit as commit_mod
    import chipcompiler.engine.storage.seal as seal_mod

    # (a) Native O_TMPFILE sealing (when kernel supports it) creates zero visible .seal.* files
    step_a = tmp_path / "01_syn_otmp"
    store_a = GenerationStore(step_a, "synthesis")
    stg = store_a.prepare_staging("A1")
    write_staged_bytes_nofollow(stg, ("nested", "out.v"), b"good_otmp")

    visible_temp_files: list[str] = []
    real_open = seal_mod.os.open

    def _spy_open(path, flags, mode=0o777, *, dir_fd=None):
        if isinstance(path, str) and path.startswith(".seal.") and (flags & os.O_CREAT):
            visible_temp_files.append(path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(seal_mod.os, "open", _spy_open)
    res_a = store_a.commit_generation("A1")
    monkeypatch.undo()
    if hasattr(os, "O_TMPFILE"):
        assert visible_temp_files == []
    assert (res_a.generation_dir / "nested" / "out.v").read_bytes() == b"good_otmp"
    assert evaluate_resume_eligibility(store_a).eligible is True

    # (b) Foreign generation moved into .seal.<uuid> before cleanup MUST survive and fail commit!
    stg2 = store_a.prepare_staging("A2")
    write_staged_bytes_nofollow(stg2, ("out.v",), b"A2")
    real_cleanup = commit_mod.cleanup_sealed_assembly

    def _inject_foreign_into_wrapper(gen_fd, assembly, *, published):
        if published:
            os.chmod(store_a.generations_root / "A1", 0o755)
            (store_a.generations_root / "A1").rename(
                store_a.generations_root / assembly.parent_name / "A1"
            )
        return real_cleanup(gen_fd, assembly, published=published)

    monkeypatch.setattr(commit_mod, "cleanup_sealed_assembly", _inject_foreign_into_wrapper)
    with pytest.raises(GenerationCommitError) as exc_foreign:
        store_a.commit_generation("A2")
    monkeypatch.undo()
    assert exc_foreign.value.code == "workspace.revision_conflict"
    # A1 was NOT recursively deleted inside .seal.<uuid>!
    seal_wrappers = [p for p in store_a.generations_root.iterdir() if p.name.startswith(".seal.")]
    assert len(seal_wrappers) == 1
    assert (seal_wrappers[0] / "A1" / "nested" / "out.v").read_bytes() == b"good_otmp"
    head_now = store_a.read_head()
    assert head_now is not None and head_now.active_generation_id == "A1"

    # (c) Failed os.mkdir(parent_name) NEVER deletes a pre-existing directory!
    step_c = tmp_path / "01_syn_mkdir"
    store_c = GenerationStore(step_c, "synthesis")
    stg_c = store_c.prepare_staging("C1")
    write_staged_bytes_nofollow(stg_c, ("out.v",), b"C1")
    store_c.generations_root.mkdir(parents=True, exist_ok=True)
    fixed_hex = "deadbeefcafebabe"
    existing_dir = store_c.generations_root / f".seal.{fixed_hex}"
    existing_dir.mkdir()
    (existing_dir / "precious.txt").write_text("KEEP_ME", encoding="utf-8")

    class _FixedUUID:
        hex = fixed_hex

    monkeypatch.setattr(seal_mod.uuid, "uuid4", lambda: _FixedUUID())
    with pytest.raises(FileExistsError):
        store_c.commit_generation("C1")
    monkeypatch.undo()
    assert (existing_dir / "precious.txt").read_text(encoding="utf-8") == "KEEP_ME"


@pytest.mark.parametrize(
    ("target", "payload"),
    [
        (
            "flow",
            json.dumps(
                {
                    "schema_version": 3.0,
                    "steps": [
                        {
                            "name": "synthesis",
                            "tool": "ecc",
                            "state": "Success",
                            "directory": "01_synthesis_ecc",
                            "category": "PNR",
                        }
                    ],
                }
            ),
        ),
        (
            "flow",
            json.dumps(
                {
                    "schema_version": 3,
                    "steps": [
                        {
                            "name": "bogus",
                            "tool": "ecc",
                            "state": "Success",
                            "directory": "01_synthesis_ecc",
                            "category": "PNR",
                        }
                    ],
                }
            ),
        ),
        (
            "state",
            json.dumps(
                {
                    "schema_version": True,
                    "step": "synthesis",
                    "tool": "ecc",
                    "state": "Success",
                }
            ),
        ),
        ("state", json.dumps({"schema_version": 1, "step": "synthesis"})),
        (
            "state",
            json.dumps(
                {
                    "schema_version": 1,
                    "step": "synthesis",
                    "tool": None,
                    "state": "Success",
                }
            ),
        ),
    ],
)
def test_r16_03_gc_suspends_on_float_bool_unknown_step_and_incomplete_state_docs(
    tmp_path: Path, target: str, payload: str
):
    """R16-03: Float/bool schema versions, unknown steps, and incomplete state.json suspend GC."""
    ws_dir = tmp_path / f"ws_r16_03_{target}"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    store = GenerationStore(step_dir, "synthesis")
    for gid in ("D", "S"):
        stg = store.prepare_staging(gid)
        write_staged_bytes_nofollow(stg, ("out.v",), gid.encode())
        store.commit_generation(gid)

    if target == "flow":
        (ws_dir / "home" / "flow.json").write_text(payload, encoding="utf-8")
    else:
        (step_dir / STATE_FILE).write_text(payload, encoding="utf-8")

    deleted, retained = GenerationStore(step_dir, "synthesis").collect_garbage()
    assert deleted == []
    assert set(retained) == {"D", "S"}


def test_r16_04_persistent_pre_replace_eio_preserves_state_and_direct_save_syncs_memory(
    tmp_path: Path, monkeypatch
):
    """R16-04: (a) Persistent pre-replace temp-file fsync EIO MUST NOT unlink committed state.json;
    (b) Direct save_ledger() after caller-side mutation restores memory alongside disk on failure.
    """
    import chipcompiler.utility.file as file_mod
    import chipcompiler.utility.json as json_mod

    ws_dir = tmp_path / "ws_r16_04"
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
    original_state_bytes = (step_dir / STATE_FILE).read_bytes()

    # (a) Persistent pre-replace regular-file fsync EIO preserves committed state.json untouched!
    real_fsync = os.fsync

    def _fail_reg_file_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode):
            raise OSError(errno.EIO, "persistent pre-replace file fsync EIO")
        real_fsync(fd)

    ws.flow.data.get("steps", [])[0]["state"] = StateEnum.Success.value
    monkeypatch.setattr(file_mod.os, "fsync", _fail_reg_file_fsync)
    assert save_ledger(ws.flow) is False
    monkeypatch.undo()
    assert (step_dir / STATE_FILE).read_bytes() == original_state_bytes
    assert ws.flow.data.get("steps", [])[0]["state"] == StateEnum.Ongoing.value
    assert load_flow_document(ws.flow.path).get("steps", [])[0]["state"] == StateEnum.Ongoing.value

    # (b) Direct save_ledger() under home-dir fsync EIO restores disk AND in-memory flow.data!
    home_st = os.stat(ws_dir / "home")
    home_id = (home_st.st_dev, home_st.st_ino)

    def _fail_home_dir_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == home_id:
            raise OSError(errno.EIO, "home dir fsync EIO")
        real_fsync(fd)

    ws.flow.data.get("steps", [])[0]["state"] = StateEnum.Success.value
    monkeypatch.setattr(file_mod.os, "fsync", _fail_home_dir_fsync)
    monkeypatch.setattr(json_mod.os, "fsync", _fail_home_dir_fsync)
    with pytest.raises(WorkspaceError) as exc:
        save_ledger(ws.flow)
    monkeypatch.undo()
    assert exc.value.details.get("commit_uncertain") is True
    assert (step_dir / STATE_FILE).read_bytes() == original_state_bytes
    assert json.loads((ws_dir / "home" / "flow.json").read_text())["steps"][0]["state"] == "Ongoing"
    assert load_flow_document(ws.flow.path).get("steps", [])[0]["state"] == "Ongoing"
    assert ws.flow.data.get("steps", [])[0]["state"] == "Ongoing"


def test_r16_05_termination_canonicalization_normalizes_empty_strings_and_unknown_status():
    """R16-05: Empty tool_id, empty host, and unknown tool_result_status merge identically."""
    a_no_tool = {"attempt_id": "a", "invocation_id": "i", "raw_returncode": -11}
    b_empty_tool = {"attempt_id": "a", "invocation_id": "i", "tool_id": "", "raw_returncode": -11}
    ab1 = deduplicate_child_terminations([a_no_tool, b_empty_tool], attempt_id="a")
    ba1 = deduplicate_child_terminations([b_empty_tool, a_no_tool], attempt_id="a")
    assert ab1 == ba1
    assert len(ab1) == 1
    assert "tool_id" not in ab1[0]

    a_host = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "runtime_identity": {"invocation_id": "i", "host": "h1"},
    }
    b_empty_host = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "runtime_identity": {"invocation_id": "i", "host": ""},
    }
    ab2 = deduplicate_child_terminations([a_host, b_empty_host], attempt_id="a")
    ba2 = deduplicate_child_terminations([b_empty_host, a_host], attempt_id="a")
    assert ab2 == ba2
    assert ab2[0]["runtime_identity"]["host"] == "h1"

    a_no_status = {"attempt_id": "a", "invocation_id": "i", "tool_id": "ecc"}
    b_unknown_status = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "tool_result_status": "bogus_status",
    }
    ab3 = deduplicate_child_terminations([a_no_status, b_unknown_status], attempt_id="a")
    ba3 = deduplicate_child_terminations([b_unknown_status, a_no_status], attempt_id="a")
    assert ab3 == ba3
    assert "tool_result_status" not in ab3[0]


def test_r17_01_exclusive_seal_link_blocks_eexist_overwrite_and_preserves_foreign_inode(
    tmp_path: Path, monkeypatch
):
    """R17-01: os.link EEXIST during O_TMPFILE seal MUST fail closed without falling back to
    os.replace or deleting a foreign destination file.
    """
    import chipcompiler.engine.storage.seal as seal_mod

    step_dir = tmp_path / "01_syn_r1701"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("E1")
    write_staged_bytes_nofollow(stg, ("out.v",), b"new_bytes")

    real_link = seal_mod.os.link
    foreign_path: list[Path] = []

    def _collide_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        if dst == "out.v" and dst_dir_fd is not None:
            # Plant a foreign file at destination right before exclusive link!
            for wrapper in store.generations_root.iterdir():
                if wrapper.name.startswith(".seal."):
                    fp = wrapper / "E1" / "out.v"
                    fp.write_bytes(b"FOREIGN_PRECIOUS")
                    foreign_path.append(fp)
            raise FileExistsError(errno.EEXIST, "File exists", dst)
        return real_link(
            src,
            dst,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(seal_mod.os, "link", _collide_link)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("E1")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None
    assert foreign_path and foreign_path[0].read_bytes() == b"FOREIGN_PRECIOUS"


def test_r17_02_pre_head_tamper_and_rename_during_uncertain_marker_blocked(
    tmp_path: Path, monkeypatch
):
    """R17-02: Mutation or same-parent rename during mark_commit_uncertain MUST abort pre-Head."""
    step_dir = tmp_path / "01_syn_r1702"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("M1")
    write_staged_bytes_nofollow(stg, ("out.v",), b"good")

    orig_mark = store.pin_registry.mark_commit_uncertain

    def _rename_during_mark(gid: str) -> None:
        orig_mark(gid)
        if gid == "M1":
            os.chmod(store.generations_root / "M1", 0o755)
            (store.generations_root / "M1").rename(store.generations_root / "M1_moved")

    monkeypatch.setattr(store.pin_registry, "mark_commit_uncertain", _rename_during_mark)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("M1")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None


def test_r17_03_cleanup_eio_and_foreign_staging_replacement_fail_safe(tmp_path: Path, monkeypatch):
    """R17-03: (a) Published wrapper cleanup EIO aborts commit before Head;
    (b) Post-Head staging cleanup NEVER deletes a foreign directory planted at .staging/<id>.
    """
    import chipcompiler.engine.storage.commit as commit_mod
    import chipcompiler.engine.storage.seal_cleanup as sc_mod

    step_a = tmp_path / "01_syn_r1703a"
    store_a = GenerationStore(step_a, "synthesis")
    stg_a = store_a.prepare_staging("W1")
    write_staged_bytes_nofollow(stg_a, ("out.v",), b"w1")

    real_listdir = sc_mod.os.listdir
    real_cleanup = commit_mod.cleanup_sealed_assembly
    target_wrapper_ino: list[int] = []

    def _capture_and_cleanup(gen_fd, assembly, *, published):
        if published:
            target_wrapper_ino.append(assembly.parent_inode[1])
        return real_cleanup(gen_fd, assembly, published=published)

    def _eio_listdir(path="."):
        if (
            isinstance(path, int)
            and target_wrapper_ino
            and os.fstat(path).st_ino == target_wrapper_ino[0]
        ):
            raise OSError(errno.EIO, "wrapper listdir EIO")
        return real_listdir(path)

    monkeypatch.setattr(commit_mod, "cleanup_sealed_assembly", _capture_and_cleanup)
    monkeypatch.setattr(sc_mod.os, "listdir", _eio_listdir)
    with pytest.raises(GenerationCommitError) as exc:
        store_a.commit_generation("W1")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    assert store_a.read_head() is None

    # (b) Replacing .staging/W2 with a foreign 0o555 directory right before post-Head cleanup
    step_b = tmp_path / "01_syn_r1703b"
    store_b = GenerationStore(step_b, "synthesis")
    stg_b = store_b.prepare_staging("W2")
    write_staged_bytes_nofollow(stg_b, ("out.v",), b"w2")

    foreign_dir = tmp_path / "foreign_precious_dir"
    foreign_dir.mkdir()
    (foreign_dir / "keep.txt").write_text("KEEP_FOREIGN", encoding="utf-8")
    os.chmod(foreign_dir / "keep.txt", 0o444)
    os.chmod(foreign_dir, 0o555)

    real_write_head = commit_mod.write_json_in_dir_fd

    def _swap_staging_on_head(*args, **kwargs):
        res = real_write_head(*args, **kwargs)
        moved = store_b.staging_root / "old_stg_w2"
        (store_b.staging_root / "W2").rename(moved)
        os.chmod(foreign_dir, 0o755)
        foreign_dir.rename(store_b.staging_root / "W2")
        os.chmod(store_b.staging_root / "W2", 0o555)
        return res

    monkeypatch.setattr(commit_mod, "write_json_in_dir_fd", _swap_staging_on_head)
    store_b.commit_generation("W2")
    monkeypatch.undo()
    assert (store_b.staging_root / "W2" / "keep.txt").read_text(encoding="utf-8") == "KEEP_FOREIGN"


def test_r17_04_existing_ledger_snapshot_read_eio_aborts_without_deleting_ledger(
    tmp_path: Path, monkeypatch
):
    """R17-04: Snapshot read EIO on existing flow.json aborts BEFORE replacing or unlinking."""
    ws_dir = tmp_path / "ws_r17_04"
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
    original_flow = (ws_dir / "home" / "flow.json").read_bytes()
    original_state = (step_dir / STATE_FILE).read_bytes()

    real_read_bytes = Path.read_bytes

    def _eio_on_flow(self: Path) -> bytes:
        if self == ws_dir / "home" / "flow.json":
            raise OSError(errno.EIO, "snapshot read EIO")
        return real_read_bytes(self)

    ws.flow.data.get("steps", [])[0]["state"] = StateEnum.Success.value
    monkeypatch.setattr(Path, "read_bytes", _eio_on_flow)
    assert save_ledger(ws.flow) is False
    monkeypatch.undo()
    assert (ws_dir / "home" / "flow.json").read_bytes() == original_flow
    assert (step_dir / STATE_FILE).read_bytes() == original_state


def test_r17_05_gc_suspends_on_malformed_or_cross_generation_pointer_digests(tmp_path: Path):
    """R17-05: Non-64-hex digest ('x') or cross-generation digest mismatch suspends GC."""
    ws_dir = tmp_path / "ws_r17_05"
    (ws_dir / "home").mkdir(parents=True)
    step_dir = ws_dir / "01_synthesis_ecc"
    store = GenerationStore(step_dir, "synthesis")

    res_d = store.commit_generation("D") if False else None
    stg_d = store.prepare_staging("D")
    write_staged_bytes_nofollow(stg_d, ("out.v",), b"D_bytes")
    res_d = store.commit_generation("D")
    stg_s = store.prepare_staging("S")
    write_staged_bytes_nofollow(stg_s, ("out.v",), b"S_bytes")
    store.commit_generation("S")

    # 1. Malformed digest 'x' in flow.json -> suspend GC
    (ws_dir / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "ecc",
                        "state": "Success",
                        "directory": "01_synthesis_ecc",
                        "category": "PNR",
                        "active_generation_id": "S",
                        "manifest_sha256": "x",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert GenerationStore(step_dir, "synthesis").collect_garbage() == ([], ["D", "S"])

    # 2. Cross-generation mismatch: S paired with D's valid digest -> suspend GC (D survives!)
    (ws_dir / "home" / "flow.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "steps": [
                    {
                        "name": "synthesis",
                        "tool": "ecc",
                        "state": "Success",
                        "directory": "01_synthesis_ecc",
                        "category": "PNR",
                        "active_generation_id": "S",
                        "manifest_sha256": res_d.head.manifest_sha256,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert GenerationStore(step_dir, "synthesis").collect_garbage() == ([], ["D", "S"])


def test_r17_06_supported_tool_result_status_failed_preserved_and_beats_ok():
    """R17-06: Producer-emitted 'failed' status survives canonicalization and beats 'ok'."""
    rec_failed = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "tool_result_status": "failed",
    }
    rec_ok = {
        "attempt_id": "a",
        "invocation_id": "i",
        "tool_id": "ecc",
        "tool_result_status": "ok",
    }
    single = deduplicate_child_terminations([rec_failed], attempt_id="a")
    assert single[0]["tool_result_status"] == "failed"
    ab = deduplicate_child_terminations([rec_failed, rec_ok], attempt_id="a")
    ba = deduplicate_child_terminations([rec_ok, rec_failed], attempt_id="a")
    assert ab == ba
    assert ab[0]["tool_result_status"] == "failed"
