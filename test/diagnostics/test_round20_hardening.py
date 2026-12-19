"""Round-21 deterministic regressions closing R20-01 through R20-08."""

import json
import os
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
            write_staged_bytes_nofollow(stg, ("b.v",), b"late_file_b")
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
