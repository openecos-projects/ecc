"""Sealed payloads may be shared; lifecycle metadata and cleanup remain local."""

import errno
import os
import stat
from pathlib import Path

import pytest

from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.engine import rerun
from chipcompiler.engine.workspace import derive
from chipcompiler.engine.workspace.clone import remove_workspace_copy
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.storage.generation import commit
from chipcompiler.storage.generation.lock import MANIFEST_NAME
from chipcompiler.storage.generation.metadata import ArtifactManifest
from chipcompiler.storage.generation.nfs import GenerationCommitError
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.storage.ledger.writer import save_ledger
from chipcompiler.utility.permissions import default_dir_mode, default_file_mode
from test.engine import test_workspace_derive as fixtures
from test.engine.test_workspace_inherited_inputs import _publish
from test.flow_fixture import publish_response

source_workspace = fixtures.source_workspace


def test_only_force_detaches_inherited_step_writes(source_workspace, tmp_path, monkeypatch):
    source = source_workspace.directory
    flow = build_flow_for_workspace(source_workspace)
    name = "post_route_lec"
    row = source_workspace.flow.get_step(name)
    row["state"] = "Success"
    parent = source / row["directory"]
    publish_response(source, parent.name)
    assert flow.save()
    private = ("script/lec_config.yaml", "log/post_route_lec.log", "data/gate_compare.v")
    shared = "data/fp/pdn_generator/power.ploc"
    for path in (*private, shared):
        (parent / path).parent.mkdir(parents=True, exist_ok=True)
        (parent / path).write_bytes(b"parent")

    child = derive.derive_workspace(source, tmp_path / "child", reset_from_step="harden")
    copied = child.directory / parent.name
    assert (copied / shared).samefile(parent / shared)
    assert all(not (copied / path).samefile(parent / path) for path in private)
    child_flow = build_flow_for_workspace(child)

    def run_steps(*, steps, prepare_step, **kwargs):
        (step,) = steps
        prepare_step(step)
        assert not (copied / shared).exists()
        for path in (*private, shared):
            (copied / path).write_bytes(b"child")
        return True

    monkeypatch.setattr(child_flow, "run_steps", run_steps)
    assert rerun.run_only(child_flow, name, force=True).executed == (name,)
    assert all((parent / path).read_bytes() == b"parent" for path in (*private, shared))


def test_legacy_readonly_generation_copied_rw_and_tampered_rejected(source_workspace, tmp_path):
    source = source_workspace.directory
    link = _publish(source_workspace)
    assert link.attempt_id is not None
    generation = source / link.step_directory / ".generations" / link.attempt_id
    payload = generation / "output/placed.def.gz"
    payload.chmod(0o444)

    # Legacy 0o444 payload with intact digest is privately copied and upgraded to user-RW.
    valid_child = derive.derive_workspace(
        source, tmp_path / "child_valid", reset_from_step="routing"
    )
    child_gen = valid_child.directory / link.step_directory / ".generations" / link.attempt_id
    child_payload = child_gen / "output/placed.def.gz"
    assert not child_payload.samefile(payload)
    assert stat.S_IMODE(child_payload.lstat().st_mode) & 0o600 == 0o600
    assert child_payload.lstat().st_nlink == 1
    assert stat.S_IMODE(payload.lstat().st_mode) == 0o444
    store = GenerationStore(valid_child.directory / link.step_directory, "cts")
    head = store.read_head()
    assert head is not None
    commit.verify_published_generation_tree(
        child_gen,
        link.attempt_id,
        ArtifactManifest.from_file(child_gen / MANIFEST_NAME),
        inode_mode="prior_generation",
    )

    # Modified writable payload is rejected before publication with zero leftovers.
    payload.chmod(0o644)
    payload.write_bytes(b"tampered")
    bad_target = tmp_path / "child_bad"
    with pytest.raises(WorkspaceLifecycleError) as error:
        derive.derive_workspace(source, bad_target, reset_from_step="routing")
    assert error.value.code == "workspace_invalid"
    assert not bad_target.exists()
    assert not list(tmp_path.glob(".child_bad.staging-*"))


def _advance(workspace, store, attempt):
    (store.prepare_staging(attempt) / "result").write_text(attempt)
    head = store.commit_generation(attempt).head
    workspace.flow.get_step(store.step_id).update(
        active_generation_id=attempt, manifest_sha256=head.manifest_sha256
    )
    assert save_ledger(workspace.flow)


def test_copy_prunes_private_and_retired_entries(source_workspace, tmp_path, monkeypatch):
    source = source_workspace.directory
    step = source_workspace.flow.get_step("cts")
    folder = source / step["directory"]
    store = GenerationStore(folder, step["name"])
    (store.prepare_staging("retired") / "large").touch()
    store.commit_generation("retired")
    link = _publish(source_workspace)
    reset = source / source_workspace.flow.get_step("routing")["directory"]
    paths = [source / "home" / name for name in (".flow.lock", ".step_locks", ".x.tmp")]
    paths += [folder / name for name in (".staging", ".quarantine", ".generations.lock", ".x.tmp")]
    paths += [
        store.generations_root / name
        for name in ("retired", ".gc.a", ".seal.b", ".pins", ".uncertain", ".store.lock", ".x.tmp")
    ]
    paths += [
        reset / name for name in ("req.json", "rsp.json", "state.json", "tool.lock", ".x.tmp")
    ]
    for path in paths:
        if not path.exists():
            path.touch()
    copy = derive.copy_workspace_tree

    def inspect(root, staging, **kwargs):
        copy(root, staging, **kwargs)
        assert not [p for p in paths if (staging / p.relative_to(root)).exists()]

    monkeypatch.setattr(derive, "copy_workspace_tree", inspect)
    target = tmp_path / "child"
    derive.derive_workspace(source, target, reset_from_step="routing")
    assert all(path.exists() for path in paths)
    assert link.attempt_id is not None
    generation = store.generations_root / link.attempt_id
    for path in (
        generation,
        generation / "output",
        generation / "rsp.json",
        generation / "output/placed.def.gz",
    ):
        copied = target / path.relative_to(source)
        assert copied.samefile(path) == path.is_file()
        assert stat.S_IMODE(copied.stat().st_mode) == (
            default_file_mode() if path.is_file() else default_dir_mode()
        )
    remove_workspace_copy(target)
    assert not target.exists()
    assert stat.S_IMODE(generation.stat().st_mode) == default_dir_mode()
    assert stat.S_IMODE((generation / "rsp.json").stat().st_mode) == default_file_mode()


@pytest.fixture(params=[False, True], ids=["linked", "EXDEV"])
def forked(source_workspace, tmp_path, monkeypatch, request):
    link = _publish(source_workspace)
    source = source_workspace.directory
    target = tmp_path / "child"
    with monkeypatch.context() as patch:
        if request.param:

            def no_link(*args, **kwargs):
                raise OSError(errno.EXDEV, "cross-device")

            patch.setattr(os, "link", no_link)
        child = derive.derive_workspace(source, target, reset_from_step="routing")
    parent_store, child_store = (
        GenerationStore(root / link.step_directory, "cts") for root in (source, target)
    )
    assert link.attempt_id is not None
    parent_gen = parent_store.generations_root / link.attempt_id
    child_gen = child_store.generations_root / link.attempt_id
    for path in ("rsp.json", "output/placed.def.gz"):
        assert (child_gen / path).samefile(parent_gen / path) != request.param
    for path in (child_gen / MANIFEST_NAME, child_store.head_path):
        assert path.stat().st_nlink == 1
    return source_workspace, parent_store, child, child_store, link.attempt_id


@pytest.mark.parametrize("child_first", [True, False])
def test_gc_only_retires_local_copy(forked, child_first):
    parent, original, child, copied, old = forked
    stores = [(child, copied), (parent, original)]
    if not child_first:
        stores.reverse()
    for workspace, store in stores:
        payload = store.generations_root / old / "output/placed.def.gz"
        assert payload.read_text() == "committed"
        assert stat.S_IMODE(payload.stat().st_mode) == default_file_mode()
        assert store.collect_garbage() == ([], [old])
        _advance(workspace, store, "next")
        assert store.collect_garbage() == ([old], ["next"])
        assert not payload.exists()


def test_refork_preserves_relocated_inode_policy(forked, tmp_path):
    _, original, child, copied, old = forked
    grandchild = derive.derive_workspace(
        child.directory, tmp_path / "grandchild", reset_from_step="routing"
    )
    third = GenerationStore(grandchild.directory / copied.step_dir.name, copied.step_id)
    source = original.generations_root / old / "rsp.json"
    parent = copied.generations_root / old / "rsp.json"
    assert (third.generations_root / old / "rsp.json").samefile(parent) == parent.samefile(source)
    for workspace, store in ((child, copied), (grandchild, third)):
        _advance(workspace, store, "next")
        assert store.collect_garbage() == ([old], ["next"])


def test_diverged_head_restores_private_or_linked_generation(forked, monkeypatch):
    _, original, _, store, old = forked
    before = original.read_head()
    (store.prepare_staging("next") / "result").write_bytes(b"new")
    persist = commit.write_json_in_dir_fd

    def diverge(fd, name, payload, **kwargs):
        inode = persist(fd, name, payload, **kwargs)
        if payload.get("active_generation_id") == "next":
            (store.generations_root / "next/result").chmod(0o644)
        return inode

    monkeypatch.setattr(commit, "write_json_in_dir_fd", diverge)
    with pytest.raises(GenerationCommitError, match="diverged"):
        store.commit_generation("next")
    assert before is not None and before.active_generation_id == old
    assert store.read_head() == original.read_head() == before


@pytest.mark.parametrize("fault", ["forged", "manifest", "tampered"])
def test_gc_rejects_unsafe_shared_payload(tmp_path: Path, fault):
    store = GenerationStore(tmp_path / "step", "synthesis")
    for attempt in ("old", "new"):
        (store.prepare_staging(attempt) / "data").write_bytes(b"valid")
        store.commit_generation(attempt)
    retired = store.generations_root / "old"
    payload = retired / "data"
    alias = tmp_path / "alias"
    if fault == "forged":
        alias.write_bytes(payload.read_bytes())
        payload.unlink()
        os.link(alias, payload)
    elif fault == "manifest":
        os.link(retired / MANIFEST_NAME, alias)
    else:
        os.link(payload, alias)
        alias.write_bytes(b"wrong")
    with pytest.raises(GenerationCommitError):
        store.collect_garbage()
    if fault == "manifest":
        assert (retired / MANIFEST_NAME).samefile(alias)
    else:
        assert payload.samefile(alias)
