"""Hardening tests for Generation storage locking, staging, GC safety, and manifest parsing."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from chipcompiler.data.step.generation_lock import generation_store_lock
from chipcompiler.data.step.generation_verify import (
    MANIFEST_NAME,
    copy_file_to_staging_nofollow,
)
from chipcompiler.diagnostics.model import ToolInvocationError, WorkspaceError
from chipcompiler.engine.step.managed import InvocationSpec, ProcessManagedToolRunner
from chipcompiler.engine.storage.generations import (
    ArtifactManifest,
    ArtifactResolver,
    GenerationCommitError,
    GenerationStore,
    ReaderPinRegistry,
    evaluate_resume_eligibility,
)


def test_f01_staging_symlinks_escaping_ids_sizer_and_lock_fd(tmp_path: Path):
    step_dir = tmp_path / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    store = GenerationStore(step_dir, "synthesis")

    stg_a = store.prepare_staging("att_A")
    (stg_a / "output").mkdir()
    (stg_a / "output" / "net.v").write_text("module orig; endmodule\n", encoding="utf-8")
    store.commit_generation("att_A")
    gen_a_net = store.generations_root / "att_A" / "output" / "net.v"
    orig_bytes = gen_a_net.read_bytes()

    # Attack 1: .staging/att_B/output is a symlink to immutable .generations/att_A/output
    stg_b = store.prepare_staging("att_B")
    (stg_b / "output").symlink_to(store.generations_root / "att_A" / "output")
    src = step_dir / "output" / "net.v"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("module tampered; endmodule\n", encoding="utf-8")
    with pytest.raises(GenerationCommitError) as exc_info:
        copy_file_to_staging_nofollow(
            stg_b, ("output", "net.v"), src, mode=0o444, error_cls=GenerationCommitError
        )
    assert exc_info.value.code == "artifact.symlink_forbidden"
    assert gen_a_net.read_bytes() == orig_bytes

    # Attack 2 (R10-01): Intermediate symlink at .staging/att_C/tools rejected by tool_result_path
    # AND by ProcessManagedToolRunner.invoke()
    victim = tmp_path / "victim_tools"
    victim.mkdir()
    stg_c = store.prepare_staging("att_C")
    (stg_c / "tools").symlink_to(victim)
    with pytest.raises(GenerationCommitError) as tr_exc:
        store.tool_result_path("att_C", "pass_1", "inv_1")
    assert tr_exc.value.code == "artifact.symlink_forbidden"
    assert list(victim.iterdir()) == []

    spec = InvocationSpec(
        argv=("true",),
        cwd=step_dir,
        step_id="synthesis",
        step_kind="synthesis",
        capability="synthesis@1",
        tool_id="ecc",
        tool_version="1.0",
        attempt_id="att_C",
        invocation_id="inv_1",
        pass_id="pass_1",
        quarantine_dir=store.quarantine_root / "att_C",
        tool_result_path=stg_c / "tools" / "pass_1" / "inv_1" / "tool-result.v1.json",
    )
    with pytest.raises(ToolInvocationError) as runner_exc:
        ProcessManagedToolRunner().invoke(spec)
    assert runner_exc.value.code == "tool.result_dir_untrusted"
    assert isinstance(runner_exc.value.__cause__, WorkspaceError)
    assert runner_exc.value.__cause__.code == "artifact.symlink_forbidden"
    assert list(victim.iterdir()) == []

    # Attack 3: Escaping attempt_id rejected
    for bad_id in ("../other", "a/b", "..", ".", ".hidden", "head.json"):
        with pytest.raises(GenerationCommitError):
            store.prepare_staging(bad_id)
        with pytest.raises(GenerationCommitError):
            store.commit_generation(bad_id)

    # Attack 4 (R10-01): Symlinked .generations root rejected BEFORE creating .store.lock
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    sym_step = tmp_path / "02_sym_step"
    sym_step.mkdir()
    (sym_step / ".generations").symlink_to(victim_dir)
    with (
        pytest.raises(GenerationCommitError) as lock_exc,
        generation_store_lock(sym_step / ".generations", error_cls=GenerationCommitError),
    ):
        pass
    assert lock_exc.value.code == "artifact.symlink_forbidden"
    assert not (victim_dir / ".store.lock").exists()


def test_f02_corrupt_or_mismatched_writer_generation_head_suspends_gc(tmp_path: Path):
    step_dir = tmp_path / "01_synthesis_ecc"
    step_dir.mkdir(parents=True)
    store = GenerationStore(step_dir, "synthesis")
    stg1 = store.prepare_staging("gen_1")
    (stg1 / "net.v").write_text("module g1; endmodule\n", encoding="utf-8")
    store.commit_generation("gen_1")
    stg2 = store.prepare_staging("gen_2")
    (stg2 / "net.v").write_text("module g2; endmodule\n", encoding="utf-8")
    c2 = store.commit_generation("gen_2", previous_active_generation_id="gen_1")

    # R10-02: Preserve exact manifest digest for gen_2 while changing Head writer_generation 2 -> 1
    store.head_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "active_generation_id": "gen_2",
                "writer_generation": 1,
                "manifest_sha256": c2.head.manifest_sha256,
                "updated_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    fresh_mismatch = GenerationStore(step_dir, "synthesis")
    deleted, retained = fresh_mismatch.collect_garbage()
    assert deleted == []
    assert sorted(retained) == ["gen_1", "gen_2"]
    assert fresh_mismatch.pin_registry.try_claim_for_deletion("gen_1") is False
    assert (store.generations_root / "gen_1" / "net.v").is_file()

    # Incomplete Head missing required writer_generation or updated_at also suspends GC
    store.head_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "active_generation_id": "gen_2",
                "manifest_sha256": c2.head.manifest_sha256,
            }
        ),
        encoding="utf-8",
    )
    fresh_incomplete = GenerationStore(step_dir, "synthesis")
    assert fresh_incomplete.collect_garbage() == ([], ["gen_1", "gen_2"])

    # Malformed JSON Head suspends GC
    store.head_path.write_text("{malformed-json", encoding="utf-8")
    fresh_bad = GenerationStore(step_dir, "synthesis")
    assert fresh_bad.collect_garbage() == ([], ["gen_1", "gen_2"])
    assert "gen_1" in fresh_bad.pin_registry.protected_generations()

    # Head pointing to missing generation suspends GC
    store.head_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "step_id": "synthesis",
                "active_generation_id": "gen_missing",
                "writer_generation": 3,
                "manifest_sha256": "0" * 64,
                "updated_at": 1.0,
            }
        ),
        encoding="utf-8",
    )
    fresh_missing = GenerationStore(step_dir, "synthesis")
    assert fresh_missing.collect_garbage() == ([], ["gen_1", "gen_2"])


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


def test_f08_malformed_manifests_frozen_relpath_and_parser_DoS_convert_to_typed_corruption(
    tmp_path: Path,
):
    step_dir = tmp_path / "01_step"
    step_dir.mkdir()
    store = GenerationStore(step_dir, "synthesis")
    resolver = ArtifactResolver(store)

    # Create a real file at name../file so only schema pattern rejection distinguishes it (R10-07)
    gen_rel_dir = store.generations_root / "gen_relpath"
    (gen_rel_dir / "name..").mkdir(parents=True)
    fbytes = b"hello"
    (gen_rel_dir / "name.." / "file").write_bytes(fbytes)
    fsha = hashlib.sha256(fbytes).hexdigest()

    cases: list[tuple[str, bytes]] = [
        ("gen_list", b"[]"),
        (
            "gen_files_none",
            json.dumps(
                {
                    "schema_version": 1,
                    "step_id": "synthesis",
                    "attempt_id": "gen_files_none",
                    "writer_generation": 1,
                    "upstream_generation_ids": {},
                    "files": None,
                }
            ).encode("utf-8"),
        ),
        (
            "gen_upstream_none",
            json.dumps(
                {
                    "schema_version": 1,
                    "step_id": "synthesis",
                    "attempt_id": "gen_upstream_none",
                    "writer_generation": 2,
                    "upstream_generation_ids": None,
                    "files": [],
                }
            ).encode("utf-8"),
        ),
        (
            "gen_missing_files",
            json.dumps(
                {
                    "schema_version": 1,
                    "step_id": "synthesis",
                    "attempt_id": "gen_missing_files",
                    "writer_generation": 3,
                    "upstream_generation_ids": {},
                }
            ).encode("utf-8"),
        ),
        # R10-07: Frozen JSON Schema forbids "name../file"
        (
            "gen_relpath",
            json.dumps(
                {
                    "schema_version": 1,
                    "step_id": "synthesis",
                    "attempt_id": "gen_relpath",
                    "writer_generation": 4,
                    "upstream_generation_ids": {},
                    "files": [
                        {
                            "relative_path": "name../file",
                            "size_bytes": len(fbytes),
                            "sha256": fsha,
                            "inode": 1,
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        # R10-07: 5,000-digit integer literal
        (
            "gen_huge_int",
            (
                '{"schema_version":1,"step_id":"synthesis","attempt_id":"gen_huge_int",'
                '"writer_generation":' + ("9" * 5000) + ',"upstream_generation_ids":{},"files":[]}'
            ).encode("utf-8"),
        ),
        # R10-07: 1,500 deeply nested JSON arrays
        ("gen_deep_nest", (b"[" * 1500) + (b"]" * 1500)),
    ]

    for idx, (gen_id, payload) in enumerate(cases, start=1):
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
                    "writer_generation": idx,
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

    # R10-07: Head with updated_at=10**350 (overflow float) converts to typed WorkspaceError
    store.head_path.write_text(
        '{"schema_version":1,"step_id":"synthesis","active_generation_id":"gen_huge_int",'
        '"writer_generation":1,"manifest_sha256":"' + ("a" * 64) + '","updated_at":1e350}',
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceError) as head_exc:
        store.read_head()
    assert head_exc.value.code == "artifact.corrupt_or_stale"
    assert evaluate_resume_eligibility(store).eligible is False
