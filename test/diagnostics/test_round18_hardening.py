"""Round-19 adversarial regressions closing R18-01, R18-02, and R18-03."""

import errno
import os
import stat
from pathlib import Path

import pytest

from chipcompiler.data.step.generation_staging import write_staged_bytes_nofollow
from chipcompiler.engine.storage.generations import (
    UNCERTAIN_DIR_NAME,
    GenerationCommitError,
    GenerationStore,
    evaluate_resume_eligibility,
)


def test_r18_01_exclusive_seal_no_overwrite_no_pathname_chmod_and_typed_fsync_error(
    tmp_path: Path, monkeypatch
):
    """R18-01: (a) Fallback O_CREAT|O_EXCL refuses overwriting a pre-existing foreign file;
    (b) Zero pathname-based os.chmod calls occur during sealing on either path;
    (c) Anonymous-inode fsync EIO converts to GenerationCommitError with Head absent.
    """
    import chipcompiler.engine.storage.seal as seal_mod

    # (a) Fallback path with foreign file planted at destination MUST fail closed without overwrite
    step_a = tmp_path / "01_syn_r1801a"
    store_a = GenerationStore(step_a, "synthesis")
    stg_a = store_a.prepare_staging("F1")
    write_staged_bytes_nofollow(stg_a, ("out.v",), b"new_data")

    real_open = seal_mod.os.open
    planted: list[Path] = []

    def _fallback_with_foreign(path, flags, mode=0o777, *, dir_fd=None):
        o_tmpfile = getattr(os, "O_TMPFILE", 0)
        if o_tmpfile and (flags & o_tmpfile) == o_tmpfile:
            raise OSError(errno.EOPNOTSUPP, "force fallback")
        if path == "out.v" and (flags & os.O_CREAT) and dir_fd is not None and not planted:
            for wrapper in store_a.generations_root.iterdir():
                if wrapper.name.startswith(".seal."):
                    fp = wrapper / "F1" / "out.v"
                    fp.write_bytes(b"FOREIGN_DO_NOT_OVERWRITE")
                    planted.append(fp)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(seal_mod.os, "open", _fallback_with_foreign)
    with pytest.raises(GenerationCommitError) as exc_a:
        store_a.commit_generation("F1")
    monkeypatch.undo()
    assert exc_a.value.code == "workspace.revision_conflict"
    assert store_a.read_head() is None
    assert planted and planted[0].read_bytes() == b"FOREIGN_DO_NOT_OVERWRITE"

    # (b) Zero pathname-based os.chmod calls occur on BOTH native O_TMPFILE and fallback paths!
    for force_fallback in (False, True):
        step_b = tmp_path / f"01_syn_r1801b_{int(force_fallback)}"
        store_b = GenerationStore(step_b, "synthesis")
        stg_b = store_b.prepare_staging("P1")
        write_staged_bytes_nofollow(stg_b, ("out.v",), b"clean")

        chmod_calls: list[object] = []

        def _forbid_chmod(path, mode, *a, _calls=chmod_calls, **kw):
            _calls.append((path, mode))
            raise AssertionError(f"pathname os.chmod must not be called: {path}")

        def _maybe_disable_tmpfile(path, flags, mode=0o777, *, dir_fd=None, _fb=force_fallback):
            o_tmpfile = getattr(os, "O_TMPFILE", 0)
            if _fb and o_tmpfile and (flags & o_tmpfile) == o_tmpfile:
                raise OSError(errno.EOPNOTSUPP, "fallback")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "chmod", _forbid_chmod)
        monkeypatch.setattr(seal_mod.os, "open", _maybe_disable_tmpfile)
        res = store_b.commit_generation("P1")
        monkeypatch.undo()
        assert chmod_calls == []
        assert (res.generation_dir / "out.v").read_bytes() == b"clean"
        assert evaluate_resume_eligibility(store_b).eligible is True

    # (c) Anonymous-inode fsync EIO raises typed GenerationCommitError (not raw OSError)
    step_c = tmp_path / "01_syn_r1801c"
    store_c = GenerationStore(step_c, "synthesis")
    stg_c = store_c.prepare_staging("EIO1")
    write_staged_bytes_nofollow(stg_c, ("out.v",), b"eio")
    real_fsync = seal_mod.os.fsync

    def _eio_reg_fsync(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "simulated anonymous inode fsync EIO")
        real_fsync(fd)

    monkeypatch.setattr(seal_mod.os, "fsync", _eio_reg_fsync)
    with pytest.raises(GenerationCommitError) as exc_c:
        store_c.commit_generation("EIO1")
    monkeypatch.undo()
    assert exc_c.value.code == "workspace.revision_conflict"
    assert store_c.read_head() is None


def test_r18_02_pre_replace_head_fence_and_post_replace_reconciliation(tmp_path: Path, monkeypatch):
    """R18-02: (a) Same-parent rename of generation A during temp Head fsync aborts BEFORE
    os.replace on both O_TMPFILE and fallback paths;
    (b) Divergence during os.replace itself reconciles Head safely (restores intact prior Head or
    removes dangling newly-created Head) while preserving COMMIT_UNCERTAIN markers.
    """
    import chipcompiler.data.step.generation_staging as staging_mod

    # (a) Pre-replace fence blocks rename during temp Head fsync on both O_TMPFILE and fallback
    real_open = staging_mod.os.open
    real_fsync = staging_mod.os.fsync
    for force_fallback in (False, True):
        step_dir = tmp_path / f"01_syn_r1802a_{int(force_fallback)}"
        store = GenerationStore(step_dir, "synthesis")
        stg = store.prepare_staging("A")
        write_staged_bytes_nofollow(stg, ("out.v",), b"good_A")
        moved = False

        def _maybe_no_tmpfile(path, flags, mode=0o777, *, dir_fd=None, _fb=force_fallback):
            o_tmpfile = getattr(os, "O_TMPFILE", 0)
            if _fb and o_tmpfile and (flags & o_tmpfile) == o_tmpfile:
                raise OSError(errno.EOPNOTSUPP, "force fallback")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def _rename_during_head_tmp_fsync(fd: int, _store=store) -> None:
            nonlocal moved
            real_fsync(fd)
            st = os.fstat(fd)
            if not moved and stat.S_ISREG(st.st_mode) and (_store.generations_root / "A").is_dir():
                moved = True
                os.chmod(_store.generations_root / "A", 0o755)
                (_store.generations_root / "A").rename(_store.generations_root / "A_relocated")

        monkeypatch.setattr(staging_mod.os, "open", _maybe_no_tmpfile)
        monkeypatch.setattr(staging_mod.os, "fsync", _rename_during_head_tmp_fsync)
        with pytest.raises(GenerationCommitError) as exc:
            store.commit_generation("A")
        monkeypatch.undo()
        assert moved is True
        assert exc.value.code == "workspace.revision_conflict"
        assert store.read_head() is None
        assert not any(
            p.name.startswith(".head.json.tmp.") for p in store.generations_root.iterdir()
        )

    # (b) Divergence during os.replace reconciles back to intact prior Head & keeps uncertain pins
    step_b = tmp_path / "01_syn_r1802b"
    store_b = GenerationStore(step_b, "synthesis")
    stg_a = store_b.prepare_staging("A")
    write_staged_bytes_nofollow(stg_a, ("out.v",), b"prior_A")
    store_b.commit_generation("A")

    stg_b = store_b.prepare_staging("B")
    write_staged_bytes_nofollow(stg_b, ("out.v",), b"next_B")
    real_replace = staging_mod.os.replace
    relocated_b = False

    def _relocate_on_head_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal relocated_b
        res = real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if not relocated_b and dst == "head.json" and (store_b.generations_root / "B").is_dir():
            relocated_b = True
            os.chmod(store_b.generations_root / "B", 0o755)
            (store_b.generations_root / "B").rename(store_b.generations_root / "B_relocated")
        return res

    monkeypatch.setattr(staging_mod.os, "replace", _relocate_on_head_replace)
    with pytest.raises(GenerationCommitError) as exc_b:
        store_b.commit_generation("B")
    monkeypatch.undo()
    assert relocated_b is True
    assert exc_b.value.code == "workspace.revision_conflict"
    head_after = store_b.read_head()
    assert head_after is not None and head_after.active_generation_id == "A"
    elig = evaluate_resume_eligibility(store_b)
    assert elig.eligible is True and elig.active_generation_id == "A"
    assert (store_b.generations_root / UNCERTAIN_DIR_NAME / "A.json").is_file()
    assert (store_b.generations_root / UNCERTAIN_DIR_NAME / "B.json").is_file()

    # (c) First-generation divergence during os.replace removes dangling Head & keeps uncertain pin
    step_c = tmp_path / "01_syn_r1802c"
    store_c = GenerationStore(step_c, "synthesis")
    stg_c = store_c.prepare_staging("C")
    write_staged_bytes_nofollow(stg_c, ("out.v",), b"only_C")
    relocated_c = False

    def _relocate_c_on_head_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        nonlocal relocated_c
        res = real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if not relocated_c and dst == "head.json" and (store_c.generations_root / "C").is_dir():
            relocated_c = True
            os.chmod(store_c.generations_root / "C", 0o755)
            (store_c.generations_root / "C").rename(store_c.generations_root / "C_relocated")
        return res

    monkeypatch.setattr(staging_mod.os, "replace", _relocate_c_on_head_replace)
    with pytest.raises(GenerationCommitError) as exc_c:
        store_c.commit_generation("C")
    monkeypatch.undo()
    assert relocated_c is True
    assert exc_c.value.code == "workspace.revision_conflict"
    assert store_c.read_head() is None
    assert (store_c.generations_root / UNCERTAIN_DIR_NAME / "C.json").is_file()


def test_r18_03_staging_bound_to_verified_fd_and_retains_mutable_staging_post_head(
    tmp_path: Path, monkeypatch
):
    """R18-03: (a) Replacing validated .staging/<id> immediately before build_sealed_assembly
    is rejected instead of publishing foreign bytes;
    (b) Post-Head commit retains mutable .staging/<id> without running speculative recursive
    unlink that could race with retained staging dir_fds.
    """
    import chipcompiler.engine.storage.commit as commit_mod

    # (a) Replacing .staging/B1 immediately before build_sealed_assembly aborts commit
    step_a = tmp_path / "01_syn_r1803a"
    store_a = GenerationStore(step_a, "synthesis")
    stg_a = store_a.prepare_staging("B1")
    write_staged_bytes_nofollow(stg_a, ("out.v",), b"trusted_bytes")

    foreign_stg = tmp_path / "foreign_b1"
    foreign_stg.mkdir()
    (foreign_stg / "out.v").write_bytes(b"FOREIGN_ATTACKER_BYTES")

    real_build = commit_mod.build_sealed_assembly

    def _swap_staging_before_seal(*args, **kwargs):
        (store_a.staging_root / "B1").rename(tmp_path / "original_b1_moved")
        foreign_stg.rename(store_a.staging_root / "B1")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(commit_mod, "build_sealed_assembly", _swap_staging_before_seal)
    with pytest.raises(GenerationCommitError) as exc:
        store_a.commit_generation("B1")
    monkeypatch.undo()
    assert exc.value.code == "workspace.revision_conflict"
    assert store_a.read_head() is None

    # (b) Committed generation retains .staging/B2 untouched (zero speculative unlink post-Head)
    step_b = tmp_path / "01_syn_r1803b"
    store_b = GenerationStore(step_b, "synthesis")
    stg_b = store_b.prepare_staging("B2")
    write_staged_bytes_nofollow(stg_b, ("out.v",), b"sealed_B2")
    res = store_b.commit_generation("B2")
    assert (res.generation_dir / "out.v").read_bytes() == b"sealed_B2"
    assert (store_b.staging_root / "B2" / "out.v").read_bytes() == b"sealed_B2"
    assert evaluate_resume_eligibility(store_b).eligible is True
