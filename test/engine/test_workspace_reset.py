"""Reset published step generations as a normal workspace owner."""

import json
import os
import stat

import pytest

from chipcompiler.data.handshake.messages import DesignFiles, ResponseStatus, StepResponse
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.engine.workspace.derive import derive_workspace
from chipcompiler.engine.workspace.reset import (
    build_flow_for_workspace,
    prepare_steps_for_rerun,
    reset_workspace_flow,
)
from chipcompiler.storage.artifacts.handshake import write_response
from chipcompiler.storage.generation.store import GenerationStore
from test.engine.workspace_fixture import workspace_spec_fixture


def _publish(store: GenerationStore, attempt_id: str, *, tool: str = "yosys") -> None:
    staging = store.prepare_staging(attempt_id)
    (staging / "output").mkdir()
    (staging / "output/shared.bin").write_bytes(b"committed")
    write_response(
        staging,
        StepResponse(
            step=store.step_id,
            tool=tool,
            attempt_id=attempt_id,
            status=ResponseStatus.SUCCESS,
            design=DesignFiles(),
            design_states=frozenset(),
            outputs={},
            design_source=None,
            upstream={},
            warnings=frozenset(),
        ),
    )
    from chipcompiler.utility.file import default_dir_mode, default_file_mode

    pointer_bytes = json.dumps({"attempt_id": attempt_id}).encode("utf-8")
    pointer = staging / "commit-pointer.json"
    pointer.write_bytes(pointer_bytes)
    generation = store.commit_generation(attempt_id).generation_dir
    sealed = generation / pointer.name
    assert not staging.exists()
    assert stat.S_IMODE(generation.stat().st_mode) == default_dir_mode()
    assert stat.S_IMODE(sealed.stat().st_mode) == default_file_mode()
    assert sealed.read_bytes() == pointer_bytes


@pytest.fixture
def completed_flow(tmp_path, minimal_ics55_pdk_factory):
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    workspace = create_workspace_from_spec(tmp_path / "workspace", spec, bindings)
    flow = build_flow_for_workspace(workspace)
    for step in workspace.flow.steps():
        step["state"] = "Success"
    first = workspace.flow.steps()[0]
    store = GenerationStore(workspace.directory / first["directory"], first["name"])
    _publish(store, "first")
    assert flow.save()
    create_engineering_snapshot(workspace)
    return flow, store


def _assert_reset(workspace) -> None:
    snapshot = read_engineering_snapshot(workspace)
    assert snapshot["cause"] == "workspace.flow_reset"
    assert snapshot["workspaceRevision"] == 2
    assert snapshot["flow"]["steps"] == workspace.flow.steps()
    assert (workspace.directory / workspace.flow.steps()[0]["directory"]).is_dir()
    for record in workspace.flow.steps():
        assert record["state"] == "Unstart"
        assert "active_generation_id" not in record
        assert "manifest_sha256" not in record
        directory = workspace.directory / record["directory"]
        assert not (directory / ".generations").exists()
        assert not (directory / ".staging").exists()
        assert not list(directory.glob(".retired-*"))


@pytest.mark.parametrize("reruns", [0, 2])
def test_reset_completed_flow_with_sealed_and_frozen_attempts(completed_flow, reruns):
    flow, store = completed_flow
    for index in range(reruns):
        output = store.step_dir / "output"
        (output / "previous").touch()
        output.chmod(0o555)
        prepare_steps_for_rerun(flow.workspace, flow, flow.workspace_steps[:1])
        assert list(output.iterdir()) == []
        _publish(store, f"rerun-{index}")
        flow.workspace.flow.steps()[0]["state"] = "Success"
        assert flow.save()

    _assert_reset(reset_workspace_flow(flow.workspace.directory, 1))


def test_reset_child_preserves_source_and_shared_inodes(completed_flow, tmp_path):
    flow, store = completed_flow
    source = flow.workspace.directory
    report = store.step_dir / "report/shared.bin"
    report.write_bytes(b"report")
    legacy_report = store.step_dir / "report/legacy_readonly.bin"
    legacy_report.write_bytes(b"legacy")
    legacy_report.chmod(0o444)
    pointer = store.generations_root / "first/commit-pointer.json"
    artifact = store.step_dir / "output" / "shared.bin"
    artifact.write_bytes(b"mutable mirror")
    artifact.chmod(0o444)

    def source_evidence():
        return {
            path: (
                path.stat().st_ino,
                stat.S_IMODE(path.stat().st_mode),
                path.read_bytes() if path.is_file() else None,
            )
            for path in [
                report,
                legacy_report,
                artifact,
                *store.generations_root.rglob("*"),
                *store.staging_root.rglob("*"),
            ]
        }

    child = tmp_path / "child"
    with store.pin_active_generation("source-reader"):
        before = source_evidence()
        derive_workspace(source, child, reset_from_step="pre_floorplan")
        child_report = child / report.relative_to(source)
        assert child_report.samefile(report)
        child_legacy = child / legacy_report.relative_to(source)
        assert not child_legacy.samefile(legacy_report)
        assert stat.S_IMODE(child_legacy.stat().st_mode) & 0o600 == 0o600
        assert child_legacy.read_bytes() == b"legacy"
        assert (child / artifact.relative_to(source)).read_bytes() == b"committed"
        child_pointer = child / pointer.relative_to(source)
        assert not child_pointer.samefile(pointer)
        assert child_pointer.read_bytes() == pointer.read_bytes()

        # Derive isolates sealed generations. Exercise reset with an extra link to the source.
        shared_pointer = child_report.with_name(pointer.name)
        shared_pointer.hardlink_to(pointer)
        assert shared_pointer.samefile(pointer)

        # An embedded link to the source store must only be unlinked.
        (child / store.step_dir.name / "source").symlink_to(store.generations_root)
        _assert_reset(reset_workspace_flow(child, 1))
        assert not (child / store.step_dir.name / "source").is_symlink()
        assert not (child / store.step_dir.name / "source").exists()
        assert source_evidence() == before


def test_reset_refuses_pinned_generation_and_requires_ledger_commit(completed_flow, monkeypatch):
    flow, store = completed_flow
    root = flow.workspace.directory
    ledger = root / "home/flow.json"
    before = ledger.read_bytes()
    with store.pin_active_generation("reader"), pytest.raises(BlockingIOError, match="pinned"):
        reset_workspace_flow(root, 1)
    assert ledger.read_bytes() == before
    with monkeypatch.context() as patch:
        patch.setattr(type(flow), "save", lambda self: False)
        with pytest.raises(OSError, match="persist flow reset"):
            reset_workspace_flow(root, 1)
    assert ledger.read_bytes() == before
    from chipcompiler.utility.file import default_file_mode

    sealed = store.generations_root / "first/commit-pointer.json"
    assert stat.S_IMODE(sealed.stat().st_mode) == default_file_mode()
    _assert_reset(reset_workspace_flow(root, 1))


def test_interrupted_cleanup_retries_without_completed_ledger_entries(completed_flow, monkeypatch):
    flow, store = completed_flow
    root = flow.workspace.directory
    second = flow.workspace.flow.steps()[1]
    _publish(
        GenerationStore(root / second["directory"], second["name"]), "second", tool=second["tool"]
    )
    assert flow.save()
    unlink = os.unlink
    removed = []

    def interrupt(name, *args, **kwargs):
        if name == "commit-pointer.json":
            if len(removed) == 1:
                raise InterruptedError("mid-reset")
            removed.append(name)
        return unlink(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt)
        with pytest.raises(InterruptedError, match="mid-reset"):
            reset_workspace_flow(root, 1, command_id="retry")

    assert not store.step_dir.exists()
    ledger = json.loads((root / "home/flow.json").read_text())
    assert {step["state"] for step in ledger["steps"]} == {"Unstart"}
    assert all("active_generation_id" not in step for step in ledger["steps"])
    assert read_engineering_snapshot(flow.workspace)["workspaceRevision"] == 1
    _assert_reset(reset_workspace_flow(root, 1, command_id="retry"))
    _assert_reset(reset_workspace_flow(root, 1, command_id="retry"))


def test_quarantine_removes_nested_frozen_staging(tmp_path):
    store = GenerationStore(tmp_path / "step", "synthesis")
    for content in ("first", "second"):
        tools = store.prepare_staging("attempt") / "tools"
        tools.mkdir()
        (tools / "report").write_text(content)
        tools.chmod(0o500)
        tools.parent.chmod(0o500)
        quarantine = store.quarantine_staging("attempt")
        assert not tools.parent.exists()
        assert (quarantine / "tools/report").read_text() == content
