"""Round-21 deterministic regressions closing R20-01 through R20-08."""

import json
import os
import stat
from pathlib import Path

import pytest

from chipcompiler.data.step.generation_staging import (
    copy_file_to_staging_nofollow,
    write_staged_bytes_nofollow,
)
from chipcompiler.engine.storage.generations import (
    UNCERTAIN_DIR_NAME,
    GenerationCommitError,
    GenerationStore,
    evaluate_resume_eligibility,
)


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def test_r20_01_in_place_head_step_id_rewrite_rejected(tmp_path: Path, monkeypatch):
    """R20-01: In-place rewrite of temp Head's step_id (preserving inode/gen/manifest_sha)
    MUST be rejected without retiring prior generation A.
    """
    import chipcompiler.data.step.generation_staging as staging_mod

    step_dir = tmp_path / "01_syn_r2001"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("A"), ("out.v",), b"prior_A")
    store.commit_generation("A")
    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"next_B")

    real_replace = staging_mod.os.replace
    tampered = False

    def _rewrite_step_id_in_place(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal tampered
        if not tampered and dst == "head.json" and str(src).startswith(".head.json.tmp."):
            tampered = True
            p = store.generations_root / str(src)
            doc = json.loads(p.read_text(encoding="utf-8"))
            doc["step_id"] = "wrong_step"
            p.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    retired: list[str] = []
    orig_retire = store.pin_registry.retire_generation
    monkeypatch.setattr(staging_mod.os, "replace", _rewrite_step_id_in_place)
    monkeypatch.setattr(
        store.pin_registry, "retire_generation", lambda g: (retired.append(g), orig_retire(g))
    )
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("B")
    monkeypatch.undo()
    assert tampered is True
    assert exc.value.code == "workspace.revision_conflict"
    assert retired == []


def test_r20_02_post_head_artifact_corruption_reconciles_to_intact_prior(
    tmp_path: Path, monkeypatch
):
    """R20-02: Corrupting B/out.v during Head replace while preserving B's root dir inode
    MUST be caught by full post-Head tree verification and reconcile Head back to intact A.
    """
    import chipcompiler.data.step.generation_staging as staging_mod

    step_dir = tmp_path / "01_syn_r2002"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("A"), ("out.v",), b"prior_A")
    store.commit_generation("A")
    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"next_B")

    real_replace = staging_mod.os.replace
    corrupted = False

    def _corrupt_b_artifact_on_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal corrupted
        res = real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if not corrupted and dst == "head.json" and (store.generations_root / "B").is_dir():
            corrupted = True
            art = store.generations_root / "B" / "out.v"
            os.chmod(art, 0o644)
            art.write_bytes(b"CORRUPT")
            os.chmod(art, 0o444)
        return res

    monkeypatch.setattr(staging_mod.os, "replace", _corrupt_b_artifact_on_replace)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("B")
    monkeypatch.undo()
    assert corrupted is True
    assert exc.value.code == "workspace.revision_conflict"
    head_now = store.read_head()
    assert head_now is not None and head_now.active_generation_id == "A"
    assert evaluate_resume_eligibility(store).eligible is True
    assert (store.generations_root / UNCERTAIN_DIR_NAME / "A.json").is_file()
    assert (store.generations_root / UNCERTAIN_DIR_NAME / "B.json").is_file()


def test_r20_03_reconciliation_refuses_to_overwrite_newer_head_c(tmp_path: Path, monkeypatch):
    """R20-03: If a newer Head C replaces head.json while B's divergence reconciliation is in
    progress, rollback MUST abort at its pre-replace fence and preserve newer Head C.
    """
    import chipcompiler.data.step.generation_staging as staging_mod
    import chipcompiler.engine.storage.commit as commit_mod

    step_dir = tmp_path / "01_syn_r2003"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("A"), ("out.v",), b"prior_A")
    res_a = store.commit_generation("A")
    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"next_B")

    newer_head_doc = {
        "schema_version": 1,
        "step_id": "synthesis",
        "active_generation_id": "C",
        "writer_generation": res_a.head.writer_generation + 5,
        "manifest_sha256": "c" * 64,
        "updated_at": res_a.head.updated_at + 10.0,
    }

    real_replace = staging_mod.os.replace
    real_write_json = commit_mod.write_json_in_dir_fd
    injected_c = False
    moved_b = False

    def _move_b_on_first_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal moved_b
        res = real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if not moved_b and dst == "head.json" and (store.generations_root / "B").is_dir():
            moved_b = True
            os.chmod(store.generations_root / "B", 0o755)
            (store.generations_root / "B").rename(store.generations_root / "B_moved")
        return res

    def _inject_head_c_during_restore(dir_fd, filename, payload, **kwargs):
        nonlocal injected_c
        if payload.get("active_generation_id") == "A" and not injected_c:
            injected_c = True
            store.head_path.write_text(
                json.dumps(newer_head_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        return real_write_json(dir_fd, filename, payload, **kwargs)

    monkeypatch.setattr(staging_mod.os, "replace", _move_b_on_first_replace)
    monkeypatch.setattr(commit_mod, "write_json_in_dir_fd", _inject_head_c_during_restore)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("B")
    monkeypatch.undo()
    assert moved_b is True and injected_c is True
    assert exc.value.code == "workspace.revision_conflict"
    head_now = store.read_head()
    assert head_now is not None and head_now.active_generation_id == "C"


def test_r20_04_rename_dir_noreplace_fails_closed_no_fallback(tmp_path: Path, monkeypatch):
    """R20-04: Pre-existing empty destination dir raises artifact.generation_exists without
    overwriting; missing renameat2 fails closed with zero racy os.rename fallback.
    """
    import chipcompiler.engine.storage.seal_cleanup as sc_mod

    # (a) Empty foreign directory at gen_fd/B survives atomic RENAME_NOREPLACE collision
    step_a = tmp_path / "01_syn_r2004a"
    store_a = GenerationStore(step_a, "synthesis")
    write_staged_bytes_nofollow(store_a.prepare_staging("B"), ("out.v",), b"good")
    foreign_empty = store_a.generations_root / "B"
    foreign_empty.mkdir(parents=True)
    foreign_ino = foreign_empty.lstat().st_ino

    with pytest.raises(GenerationCommitError) as exc_a:
        store_a.commit_generation("B")
    assert exc_a.value.code == "artifact.generation_exists"
    assert foreign_empty.is_dir() and foreign_empty.lstat().st_ino == foreign_ino
    assert store_a.read_head() is None

    # (b) Unavailable renameat2 fails closed instead of falling back to racy os.rename
    step_b = tmp_path / "01_syn_r2004b"
    store_b = GenerationStore(step_b, "synthesis")
    write_staged_bytes_nofollow(store_b.prepare_staging("B2"), ("out.v",), b"good")
    monkeypatch.setattr(sc_mod, "_LIBC_RENAMEAT2", None)
    with pytest.raises(GenerationCommitError) as exc_b:
        store_b.commit_generation("B2")
    monkeypatch.undo()
    assert exc_b.value.code == "workspace.revision_conflict"
    assert store_b.read_head() is None


def test_r20_06_concurrent_staging_file_addition_detected(tmp_path: Path, monkeypatch):
    """R20-06: Adding a new file B.v into staging after Pass-1 enumeration MUST abort commit."""
    import chipcompiler.engine.storage.commit as commit_mod

    step_dir = tmp_path / "01_syn_r2006"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("S1")
    write_staged_bytes_nofollow(stg, ("a.v",), b"file_a")

    real_build = commit_mod.build_sealed_assembly
    added = False

    def _add_file_after_pass1(**kwargs):
        nonlocal added
        if not added:
            added = True
            assert (stat.S_IMODE(stg.lstat().st_mode) & 0o222) == 0
            if not _is_root():
                with pytest.raises(PermissionError):
                    write_staged_bytes_nofollow(stg, ("b.v",), b"blocked_by_quiescence")
            os.chmod(stg, 0o755)
            write_staged_bytes_nofollow(stg, ("b.v",), b"late_file_b")
            os.chmod(stg, 0o500)
        return real_build(**kwargs)

    monkeypatch.setattr(commit_mod, "build_sealed_assembly", _add_file_after_pass1)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("S1")
    monkeypatch.undo()
    assert added is True
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None


def test_r20_07_staging_helpers_zero_unlink_and_dest_verification(tmp_path: Path, monkeypatch):
    """R20-07: write_staged_bytes_nofollow and copy_file_to_staging_nofollow never invoke
    os.unlink on failure and reject destination substitution.
    """
    import chipcompiler.data.step.generation_staging as staging_mod

    stg = tmp_path / "stg_r2007"
    stg.mkdir()
    src = tmp_path / "src.v"
    src.write_bytes(b"source_bytes")

    unlinks: list[object] = []

    def _forbid_unlink(path, *, dir_fd=None):
        unlinks.append((path, dir_fd))
        raise AssertionError(f"staging helper must not call os.unlink: {path}")

    real_replace = staging_mod.os.replace
    swapped = False

    def _swap_dest_after_replace(s, d, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal swapped
        res = real_replace(s, d, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if not swapped and d == "dst.v":
            swapped = True
            (stg / "dst.v").rename(stg / "dst_orig")
            (stg / "dst.v").write_bytes(b"substituted")
        return res

    monkeypatch.setattr(staging_mod.os, "unlink", _forbid_unlink)
    write_staged_bytes_nofollow(stg, ("ok1.v",), b"bytes_ok")
    copy_file_to_staging_nofollow(stg, ("ok2.v",), src)
    assert (stg / "ok1.v").read_bytes() == b"bytes_ok"
    assert (stg / "ok2.v").read_bytes() == b"source_bytes"

    monkeypatch.setattr(staging_mod.os, "replace", _swap_dest_after_replace)
    with pytest.raises(Exception, match="identity diverged"):
        write_staged_bytes_nofollow(stg, ("dst.v",), b"trusted")
    monkeypatch.undo()
    assert swapped is True
    assert unlinks == []


def test_r20_08_absent_head_rejected_when_previous_active_generation_required(tmp_path: Path):
    """R20-08: Supplying previous_active_generation_id when Head is absent MUST fail CAS."""
    step_dir = tmp_path / "01_syn_r2008"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"data")

    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("B", previous_active_generation_id="A")
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None


def test_r20_05_zero_abort_rmdir_on_seal_failure(tmp_path: Path, monkeypatch):
    """R20-05: Aborting mid-seal invokes zero os.rmdir or os.unlink calls."""
    import errno
    import stat

    import chipcompiler.engine.storage.seal as seal_mod
    import chipcompiler.engine.storage.seal_cleanup as sc_mod

    step_dir = tmp_path / "01_syn_r2005"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("AB1"), ("out.v",), b"payload")

    real_fsync = seal_mod.os.fsync
    rmdirs: list[object] = []

    def _fail_reg_fsync(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "abort seal")
        real_fsync(fd)

    def _forbid_rmdir(path, *, dir_fd=None):
        rmdirs.append((path, dir_fd))
        raise AssertionError(f"abort path must not call os.rmdir: {path}")

    monkeypatch.setattr(seal_mod.os, "fsync", _fail_reg_fsync)
    monkeypatch.setattr(sc_mod.os, "rmdir", _forbid_rmdir)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("AB1")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    assert rmdirs == []


def test_r21_01_single_stable_lock_identity_before_and_after_home_exists(tmp_path: Path):
    """R21-01: Step lock uses ONE stable path (<ws>/home/.step_locks/<step>.lock) regardless of
    whether ws/home/ existed before the first writer started.
    """
    from chipcompiler.data.step.generation_lock import STEP_LOCKS_DIR_NAME, _open_step_lock_fd
    from chipcompiler.diagnostics.model import WorkspaceError

    ws_dir = tmp_path / "ws_r2101"
    ws_dir.mkdir()
    step_dir = ws_dir / "01_synthesis_ecc"
    assert not (ws_dir / "home").exists()

    first = _open_step_lock_fd(step_dir, create=True, error_cls=WorkspaceError)
    assert first is not None
    p1, l1 = first
    try:
        ino1 = (os.fstat(l1).st_dev, os.fstat(l1).st_ino)
        assert (ws_dir / "home" / STEP_LOCKS_DIR_NAME / "01_synthesis_ecc.lock").is_file()
        second = _open_step_lock_fd(step_dir, create=True, error_cls=WorkspaceError)
        assert second is not None
        p2, l2 = second
        try:
            ino2 = (os.fstat(l2).st_dev, os.fstat(l2).st_ino)
            assert ino1 == ino2
        finally:
            os.close(l2)
            os.close(p2)
    finally:
        os.close(l1)
        os.close(p1)


def test_r21_02_uncertain_symlink_rejected_and_head_preserved(tmp_path: Path):
    """R21-02: Pre-existing .uncertain -> . symlink with attempt_id='head' MUST fail closed
    without following the symlink or deleting head.json.
    """
    step_dir = tmp_path / "01_syn_r2102"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("A"), ("out.v",), b"prior_A")
    store.commit_generation("A")
    head_before = store.head_path.read_bytes()

    uncertain_link = store.generations_root / UNCERTAIN_DIR_NAME
    if uncertain_link.exists():
        for f in uncertain_link.iterdir():
            f.unlink()
        uncertain_link.rmdir()
    os.symlink(".", uncertain_link)

    write_staged_bytes_nofollow(store.prepare_staging("head"), ("out.v",), b"new_head")
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("head")
    assert exc.value.code == "artifact.symlink_forbidden"
    assert store.head_path.read_bytes() == head_before


def test_r21_03_reconciliation_rejects_mismatched_prior_writer_generation(
    tmp_path: Path, monkeypatch
):
    """R21-03: Prior Head whose writer_generation disagrees with its manifest MUST NOT be
    restored during rollback reconciliation.
    """
    import chipcompiler.data.step.generation_staging as staging_mod

    step_dir = tmp_path / "01_syn_r2103"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("A"), ("out.v",), b"prior_A")
    store.commit_generation("A")

    # Mutate prior head.json writer_generation so it disagrees with A's manifest (writer_gen=1)
    bad_head = json.loads(store.head_path.read_text(encoding="utf-8"))
    bad_head["writer_generation"] = 99
    store.head_path.write_text(
        json.dumps(bad_head, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"next_B")
    real_replace = staging_mod.os.replace
    replace_count = 0

    def _move_b_after_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal replace_count
        res = real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if dst == "head.json":
            replace_count += 1
            if replace_count == 1 and (store.generations_root / "B").is_dir():
                os.chmod(store.generations_root / "B", 0o755)
                (store.generations_root / "B").rename(store.generations_root / "B_moved")
        return res

    monkeypatch.setattr(staging_mod.os, "replace", _move_b_after_replace)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("B")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    # Rollback MUST NOT write a second os.replace restoring inconsistent writer_generation=99 A
    assert replace_count == 1
    assert evaluate_resume_eligibility(store).eligible is False


def test_r21_04_moving_file_between_sibling_staging_dirs_detected(tmp_path: Path, monkeypatch):
    """R21-04: Moving a staged file between sibling dirs during enumeration mutates dir
    timestamps and aborts commit instead of omitting a continuously present artifact.
    """
    import chipcompiler.engine.storage.seal_cleanup as sc_mod

    step_dir = tmp_path / "01_syn_r2104"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("M1")
    write_staged_bytes_nofollow(stg, ("d1", "keep.v"), b"keep")
    write_staged_bytes_nofollow(stg, ("d2", "mover.v"), b"mover")

    real_listdir = sc_mod.os.listdir
    d1_visits = 0
    moved = False

    def _move_between_siblings(path="."):
        nonlocal d1_visits, moved
        names = real_listdir(path)
        if names == ["keep.v"]:
            d1_visits += 1
            if not moved and d1_visits == 3 and (stg / "d2" / "mover.v").exists():
                moved = True
                assert (stat.S_IMODE((stg / "d1").lstat().st_mode) & 0o222) == 0
                assert (stat.S_IMODE((stg / "d2").lstat().st_mode) & 0o222) == 0
                if not _is_root():
                    with pytest.raises(PermissionError):
                        (stg / "d2" / "mover.v").rename(stg / "d1" / "mover.v")
                os.chmod(stg / "d1", 0o755)
                os.chmod(stg / "d2", 0o755)
                (stg / "d2" / "mover.v").rename(stg / "d1" / "mover.v")
                os.chmod(stg / "d1", 0o500)
                os.chmod(stg / "d2", 0o500)
        return names

    monkeypatch.setattr(sc_mod.os, "listdir", _move_between_siblings)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("M1")
    monkeypatch.undo()
    assert moved is True
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None


def test_r21_05_leftover_staging_tmp_entry_rejected(tmp_path: Path):
    """R21-05: Leftover .<leaf>.tmp.* file inside staging aborts commit instead of publishing."""
    step_dir = tmp_path / "01_syn_r2105"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("T1")
    write_staged_bytes_nofollow(stg, ("out.v",), b"good")
    (stg / ".out.v.tmp.9999.deadbeef").write_bytes(b"stale_temp")

    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("T1")
    assert exc.value.code == "workspace.revision_conflict"
    assert store.read_head() is None


def test_r22_01_128_char_and_multibyte_generation_ids_bounded_temp_names(tmp_path: Path):
    """R22-01: Valid 128-char ASCII and 240-byte multibyte IDs commit cleanly with fixed-length
    bounded temp names; >240-byte multibyte IDs are rejected upfront before publication.
    """
    for idx, gen_id in enumerate(("g" * 128, "é" * 120)):
        step_dir = tmp_path / f"01_syn_r2201_{idx}"
        store = GenerationStore(step_dir, "synthesis")
        write_staged_bytes_nofollow(store.prepare_staging(gen_id), ("out.v",), b"long_id_ok")

        res = store.commit_generation(gen_id)
        assert res.generation_id == gen_id
        head = store.read_head()
        assert head is not None and head.active_generation_id == gen_id
        assert evaluate_resume_eligibility(store).eligible is True

    # 124-char multibyte ID (248 UTF-8 bytes > 240-byte cap) & lone surrogates rejected cleanly
    step_bad = tmp_path / "01_syn_r2201_bad"
    store_bad = GenerationStore(step_bad, "synthesis")
    for bad_id in ("é" * 124, "\ud800"):
        with pytest.raises(GenerationCommitError) as exc:
            store_bad.prepare_staging(bad_id)
        assert exc.value.code == "artifact.path_traversal"


def test_r22_02_symlinked_per_gen_pin_dir_blocks_gc_and_release_checks_regular(tmp_path: Path):
    """R22-02: Symlinked .pins/<gen_id> fails closed (prevents GC claim and stays protected),
    and release_pin rejects symlinked pin marker files.
    """
    from chipcompiler.engine.storage.generations import PINS_DIR_NAME

    step_dir = tmp_path / "01_syn_r2202"
    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("A"), ("out.v",), b"A")
    store.commit_generation("A")
    pin_a = store.pin_registry.acquire_pin("A", reader_instance_id="r1")
    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"B")
    store.commit_generation("B")

    # Replace .pins/A with a symlink -> fresh store MUST treat A as protected & unclaimable
    pins_a = store.generations_root / PINS_DIR_NAME / "A"
    target_dir = tmp_path / "ext_pins"
    target_dir.mkdir()
    for f in pins_a.iterdir():
        f.unlink()
    pins_a.rmdir()
    os.symlink(target_dir, pins_a)

    peer = GenerationStore(step_dir, "synthesis")
    assert "A" in peer.pin_registry.protected_generations()
    assert peer.pin_registry.try_claim_for_deletion("A") is False
    deleted, retained = peer.collect_garbage()
    assert "A" not in deleted and "A" in retained

    # Release against a symlinked pin marker file MUST reject with artifact.symlink_forbidden
    pins_a.unlink()
    pins_a.mkdir()
    victim = tmp_path / "victim.json"
    victim.write_text("KEEP", encoding="utf-8")
    os.symlink(victim, pins_a / f"{pin_a.pin_id}.json")
    with pytest.raises(GenerationCommitError) as exc:
        peer.pin_registry.release_pin(pin_a)
    assert exc.value.code == "artifact.symlink_forbidden"
    assert victim.read_text(encoding="utf-8") == "KEEP"


def test_r22_03_reconciliation_rejects_prior_head_from_other_step(tmp_path: Path, monkeypatch):
    """R22-03: Prior Head + manifest belonging to a different step_id MUST NOT be restored."""
    import chipcompiler.data.step.generation_staging as staging_mod

    step_dir = tmp_path / "01_syn_r2203"
    foreign_store = GenerationStore(step_dir, "other_step")
    write_staged_bytes_nofollow(foreign_store.prepare_staging("A"), ("out.v",), b"foreign_step")
    foreign_store.commit_generation("A")

    store = GenerationStore(step_dir, "synthesis")
    write_staged_bytes_nofollow(store.prepare_staging("B"), ("out.v",), b"syn_B")
    real_replace = staging_mod.os.replace
    replace_count = 0

    def _move_b_after_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal replace_count
        res = real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if dst == "head.json":
            replace_count += 1
            if replace_count == 1 and (store.generations_root / "B").is_dir():
                os.chmod(store.generations_root / "B", 0o755)
                (store.generations_root / "B").rename(store.generations_root / "B_moved")
        return res

    monkeypatch.setattr(staging_mod.os, "replace", _move_b_after_replace)
    with pytest.raises(GenerationCommitError) as exc:
        store.commit_generation("B")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    assert replace_count == 1


def test_r22_04_repeated_sibling_moves_blocked_by_staging_quiescence(tmp_path: Path, monkeypatch):
    """R22-04: Quiescing staging directories to 0o500 BEFORE Pass-1 enumeration blocks repeated
    sibling-directory moves (even with frozen timestamps) with EACCES so no artifact is omitted.
    """
    import chipcompiler.engine.storage.seal_cleanup as sc_mod

    step_dir = tmp_path / "01_syn_r2204"
    store = GenerationStore(step_dir, "synthesis")
    stg = store.prepare_staging("FM1")
    write_staged_bytes_nofollow(stg, ("d1", "keep.v"), b"keep")
    write_staged_bytes_nofollow(stg, ("d2", "mover.v"), b"mover")

    real_listdir = sc_mod.os.listdir
    real_fstat = sc_mod.os.fstat
    d1_ino = (stg / "d1").lstat().st_ino
    d2_ino = (stg / "d2").lstat().st_ino
    eacces_blocks = 0
    quiesced_inos: set[int] = set()

    def _frozen_fstat(fd: int):
        st = real_fstat(fd)
        if st.st_ino in {d1_ino, d2_ino}:
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    0,
                    0,
                    0,
                )
            )
        return st

    def _attempt_repeated_move(path="."):
        nonlocal eacces_blocks
        names = real_listdir(path)
        # During Pass-1/2 scans (when d1 & d2 are quiesced 0o500), try moving mover.v on every sweep
        if (
            isinstance(path, int)
            and real_fstat(path).st_ino in {d1_ino, d2_ino}
            and (real_fstat(path).st_mode & 0o222) == 0
        ):
            quiesced_inos.add(real_fstat(path).st_ino)
            if _is_root():
                # Root (CAP_DAC_OVERRIDE) bypasses POSIX 0o500 mode bits in CI containers.
                eacces_blocks += 1
            else:
                src = (
                    stg / "d2" / "mover.v"
                    if (stg / "d2" / "mover.v").exists()
                    else stg / "d1" / "mover.v"
                )
                dst = stg / "d1" / "mover.v" if src.parent.name == "d2" else stg / "d2" / "mover.v"
                try:
                    src.rename(dst)
                except PermissionError:
                    eacces_blocks += 1
        return names

    monkeypatch.setattr(sc_mod.os, "fstat", _frozen_fstat)
    monkeypatch.setattr(sc_mod.os, "listdir", _attempt_repeated_move)
    res = store.commit_generation("FM1")
    monkeypatch.undo()
    assert quiesced_inos == {d1_ino, d2_ino}
    assert eacces_blocks >= 2
    assert (res.generation_dir / "d1" / "keep.v").read_bytes() == b"keep"
    assert (res.generation_dir / "d2" / "mover.v").read_bytes() == b"mover"
    assert evaluate_resume_eligibility(store).eligible is True


def test_r20_04c_rename_dir_noreplace_nfsv3_einval_fallback(tmp_path: Path, monkeypatch):
    """NFSv3 rejects renameat2(RENAME_NOREPLACE) with EINVAL; fallback must publish cleanly
    when destination is absent while still preserving pre-existing empty directories."""
    import ctypes
    import errno

    import chipcompiler.engine.storage.seal_cleanup as sc_mod

    def _einval_renameat2(*_args):
        ctypes.set_errno(errno.EINVAL)
        return -1

    monkeypatch.setattr(sc_mod, "_LIBC_RENAMEAT2", _einval_renameat2)

    # (a) Clean commit succeeds when destination does not exist
    store_ok = GenerationStore(tmp_path / "01_syn_nfs_ok", "synthesis")
    write_staged_bytes_nofollow(store_ok.prepare_staging("N1"), ("out.v",), b"nfs-ok")
    res = store_ok.commit_generation("N1")
    assert (res.generation_dir / "out.v").read_bytes() == b"nfs-ok"
    assert evaluate_resume_eligibility(store_ok).eligible is True

    # (b) Pre-existing empty foreign directory still survives with artifact.generation_exists
    store_col = GenerationStore(tmp_path / "01_syn_nfs_col", "synthesis")
    write_staged_bytes_nofollow(store_col.prepare_staging("N2"), ("out.v",), b"new")
    foreign_empty = store_col.generations_root / "N2"
    foreign_empty.mkdir(parents=True)
    foreign_ino = foreign_empty.lstat().st_ino
    with pytest.raises(GenerationCommitError) as exc:
        store_col.commit_generation("N2")
    monkeypatch.undo()
    assert exc.value.code == "artifact.generation_exists"
    assert foreign_empty.is_dir() and foreign_empty.lstat().st_ino == foreign_ino
    assert store_col.read_head() is None
