"""Zero-copy generation projection, pre-rerun hardlink break, and auto-GC tests."""

import json
import os
import stat
from pathlib import Path

import pytest

import chipcompiler.engine.flow.runner as flow_runner_mod
import chipcompiler.storage.generation.reflink as reflink_mod
import chipcompiler.storage.generation.seal as seal_mod
import chipcompiler.storage.generation.staging as staging_mod
from chipcompiler.data.handshake.messages import DesignFiles, ResponseStatus, StepResponse
from chipcompiler.data.types import StateEnum
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.engine.snapshot.store import create_engineering_snapshot
from chipcompiler.engine.workspace.derive import derive_workspace
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.runtime.protocol.worker import StepExecutionResult
from chipcompiler.storage.artifacts.handshake import write_response
from chipcompiler.storage.generation.commit import verify_published_generation_tree
from chipcompiler.storage.generation.nfs import GenerationCommitError
from chipcompiler.storage.generation.reflink import (
    project_generation_to_live,
    unlink_shared_live_artifacts,
)
from chipcompiler.storage.generation.staging import (
    copy_file_to_staging_nofollow,
    write_staged_bytes_nofollow,
)
from chipcompiler.storage.generation.store import ArtifactResolver, GenerationStore
from chipcompiler.storage.ledger.writer import commit_step_generation_pointer, reset_step_record
from chipcompiler.utility.permissions import default_file_mode
from test.engine.workspace_fixture import workspace_spec_fixture


def _stage_and_commit_payloads(
    store: GenerationStore,
    attempt_id: str,
    payloads: dict[str, bytes],
    *,
    tool: str = "yosys",
    keep_uncertain_for_ledger: bool = False,
):
    """Write live payload files under *store.step_dir*, stage them, and commit."""
    staging = store.prepare_staging(attempt_id)
    for rel, raw in payloads.items():
        live = store.step_dir / rel
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_bytes(raw)
        copy_file_to_staging_nofollow(staging, tuple(rel.split("/")), live)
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
    write_staged_bytes_nofollow(
        staging,
        ("commit-pointer.json",),
        (json.dumps({"attempt_id": attempt_id}, sort_keys=True) + "\n").encode("utf-8"),
    )
    return store.commit_generation(
        attempt_id,
        keep_uncertain_for_ledger=keep_uncertain_for_ledger,
    )


def test_post_commit_projection_shares_inode_and_supports_ficlone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Projection hardlinks payload files on non-CoW FS and clones with nlink=1 under FICLONE."""
    step_dir = tmp_path / "01_synthesis_yosys"
    store = GenerationStore(step_dir, "synthesis")
    heavy_payloads = {
        "output/net.v": b"module top; endmodule\n",
        "report/timing.rpt": b"wns 0.12\n",
        "feature/layout.bin": b"\x00\x01\x02layout",
        "analysis/metrics.csv": b"metric,value\narea,42\n",
    }
    metadata_payloads = {
        "feature/synthesis.step.json": b'{"ok": true}\n',
        "analysis/qor_metrics.json": b'{"area": 42}\n',
    }
    payloads = {**heavy_payloads, **metadata_payloads}

    # (a) Non-CoW filesystem fallback: atomic hardlink + replace for heavy payloads;
    # rewritable JSON metadata stays independent so in-place writes never mutate generations.
    monkeypatch.setattr(reflink_mod, "try_ficlone", lambda _src, _dst: False)
    monkeypatch.setattr(staging_mod, "try_ficlone", lambda _src, _dst: False)
    monkeypatch.setattr(seal_mod, "try_ficlone", lambda _src, _dst: False)
    commit1 = _stage_and_commit_payloads(store, "gen1", payloads)
    (step_dir / "rsp.json").write_bytes((commit1.generation_dir / "rsp.json").read_bytes())
    (step_dir / "commit-pointer.json").write_bytes(
        (commit1.generation_dir / "commit-pointer.json").read_bytes()
    )

    projected = project_generation_to_live(step_dir, commit1.generation_dir, commit1.manifest)
    assert projected == len(heavy_payloads)

    expected_mode = default_file_mode()
    for rel, raw in heavy_payloads.items():
        live = step_dir / rel
        gen_file = commit1.generation_dir / rel
        assert not live.is_symlink()
        assert live.samefile(gen_file)
        st = live.lstat()
        assert st.st_nlink == 2
        assert stat.S_IMODE(st.st_mode) == expected_mode
        assert live.read_bytes() == raw

    # Rewritable JSON metadata and root metadata JSONs remain independent nlink == 1 inodes.
    for rel in (*metadata_payloads, "rsp.json", "commit-pointer.json", "artifact-manifest.v1.json"):
        gen_meta = commit1.generation_dir / rel
        assert gen_meta.lstat().st_nlink == 1
        if (step_dir / rel).exists():
            assert not (step_dir / rel).samefile(gen_meta)

    # Same-size live file with different bytes must NOT be overwritten by projection.
    unlink_shared_live_artifacts(step_dir)
    newer_bytes = b"MODIFIED_SAME_LEN_NETV"
    assert len(newer_bytes) == len(heavy_payloads["output/net.v"])
    (step_dir / "output/net.v").write_bytes(newer_bytes)
    assert project_generation_to_live(step_dir, commit1.generation_dir, commit1.manifest) == 0
    assert (step_dir / "output/net.v").read_bytes() == newer_bytes
    assert not (step_dir / "output/net.v").samefile(commit1.generation_dir / "output/net.v")

    verify_published_generation_tree(
        commit1.generation_dir, "gen1", commit1.manifest, allow_shared_payload=True
    )
    assert ArtifactResolver(store).verify_head_manifest(commit1.head) == commit1.manifest

    # (b) CoW FICLONE path across staging, sealing, and live projection.
    ficlone_calls = 0

    def _fake_ficlone(src_fd: int, dst_fd: int) -> bool:
        nonlocal ficlone_calls
        ficlone_calls += 1
        data = os.pread(src_fd, 16 * 1024 * 1024, 0)
        os.ftruncate(dst_fd, 0)
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            written = os.pwrite(dst_fd, view[offset:], offset)
            offset += written
        return True

    monkeypatch.setattr(reflink_mod, "try_ficlone", _fake_ficlone)
    monkeypatch.setattr(staging_mod, "try_ficlone", _fake_ficlone)
    monkeypatch.setattr(seal_mod, "try_ficlone", _fake_ficlone)

    unlink_shared_live_artifacts(step_dir)
    payloads_v2 = {rel: raw + b"// v2\n" for rel, raw in payloads.items()}
    commit2 = _stage_and_commit_payloads(store, "gen2", payloads_v2)
    projected2 = project_generation_to_live(step_dir, commit2.generation_dir, commit2.manifest)
    assert projected2 == len(payloads_v2)
    assert ficlone_calls >= 3 * len(payloads_v2)

    for rel, raw in payloads_v2.items():
        live = step_dir / rel
        gen_file = commit2.generation_dir / rel
        assert not live.is_symlink()
        assert not live.samefile(gen_file)
        assert live.lstat().st_nlink == 1
        assert gen_file.lstat().st_nlink == 1
        assert stat.S_IMODE(live.lstat().st_mode) == expected_mode
        assert live.read_bytes() == raw
    assert ArtifactResolver(store).verify_head_manifest(commit2.head) == commit2.manifest


def test_pre_rerun_unlink_breaks_shared_hardlinks_preserving_prior_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlinking shared live payload files before rerun keeps prior generation bit-identical."""
    monkeypatch.setattr(reflink_mod, "try_ficlone", lambda _src, _dst: False)
    step_dir = tmp_path / "01_synthesis_yosys"
    store = GenerationStore(step_dir, "synthesis")
    commit1 = _stage_and_commit_payloads(
        store,
        "gen1",
        {
            "output/net.v": b"v1_netlist",
            "report/sub/metrics.txt": b"v1_metrics",
        },
    )
    assert project_generation_to_live(step_dir, commit1.generation_dir, commit1.manifest) == 2

    extra_unshared = step_dir / "output/extra.txt"
    extra_unshared.write_bytes(b"independent")
    symlink_entry = step_dir / "output/link.v"
    symlink_entry.symlink_to(commit1.generation_dir / "output/net.v")

    unlinked = unlink_shared_live_artifacts(step_dir)
    assert unlinked == 2
    assert not (step_dir / "output/net.v").exists()
    assert not (step_dir / "report/sub/metrics.txt").exists()
    assert extra_unshared.read_bytes() == b"independent"
    assert symlink_entry.is_symlink()

    gen_net = commit1.generation_dir / "output/net.v"
    assert gen_net.lstat().st_nlink == 1
    assert gen_net.read_bytes() == b"v1_netlist"

    # Writing a new rerun file in place must never mutate gen1.
    (step_dir / "output/net.v").write_bytes(b"v2_netlist")
    assert gen_net.read_bytes() == b"v1_netlist"
    assert (commit1.generation_dir / "report/sub/metrics.txt").read_bytes() == b"v1_metrics"


def test_auto_gc_after_terminal_success_reclaims_retired_generation(
    tmp_path: Path, minimal_ics55_pdk_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completing a rerun via EngineFlow.run_step automatically reclaims retired generations."""
    monkeypatch.setattr(reflink_mod, "try_ficlone", lambda _src, _dst: False)
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    workspace = create_workspace_from_spec(tmp_path / "workspace", spec, bindings)
    flow = build_flow_for_workspace(workspace)

    first_record = workspace.flow.steps()[0]
    first_step = flow.workspace_steps[0]
    step_dir = Path(first_step.directory)
    store = GenerationStore(step_dir, first_step.name)

    commit1 = _stage_and_commit_payloads(store, "gen1", {"output/design.v": b"gen1_bytes"})
    assert project_generation_to_live(step_dir, commit1.generation_dir, commit1.manifest) == 1
    first_record["state"] = StateEnum.Success.value
    assert flow.save()

    # Transition back to Unstart before rerun (clearing stale generation pointer like rerun prep).
    reset_step_record(first_record)
    assert flow.save()

    # Stub worker execution that performs a new generation commit + live projection.
    attempt_num = 1

    def _fake_execute_tool_step(*_args, **_kwargs) -> StepExecutionResult:
        nonlocal attempt_num
        attempt_num += 1
        gid = f"gen{attempt_num}"
        unlink_shared_live_artifacts(step_dir)
        commit_new = _stage_and_commit_payloads(
            store,
            gid,
            {"output/design.v": f"{gid}_bytes".encode()},
            keep_uncertain_for_ledger=True,
        )
        project_generation_to_live(step_dir, commit_new.generation_dir, commit_new.manifest)
        assert commit_step_generation_pointer(
            workspace.flow,
            first_step.name,
            commit_new.generation_id,
            commit_new.head.manifest_sha256,
        )
        return StepExecutionResult(
            error=None,
            elapsed_seconds=0.1,
            peak_memory_mb=12.0,
            runtime="00:00:00",
        )

    monkeypatch.setattr(flow_runner_mod, "execute_tool_step", _fake_execute_tool_step)
    monkeypatch.setattr(flow, "check_step_result", lambda **_kw: True)
    monkeypatch.setattr(flow_runner_mod, "_save_step_qor_facts", lambda *_a, **_kw: True)
    monkeypatch.setattr(flow_runner_mod, "_refresh_qor_report", lambda *_a, **_kw: True)
    monkeypatch.setattr(flow_runner_mod, "_refresh_signoff_checklist", lambda *_a, **_kw: True)
    monkeypatch.setattr(flow_runner_mod, "_sync_step_checklist", lambda *_a, **_kw: None)

    assert flow.run_step(first_step, rerun=True) == StateEnum.Success
    assert not (store.generations_root / "gen1").exists()
    assert (store.generations_root / "gen2").is_dir()
    assert (step_dir / "output/design.v").samefile(store.generations_root / "gen2/output/design.v")
    assert (step_dir / "output/design.v").read_bytes() == b"gen2_bytes"

    # Auto-GC maintenance exceptions (e.g., RecursionError) must never break persisted Success.
    reset_step_record(first_record)
    assert flow.save()

    def _boom_gc(self) -> tuple[list[str], list[str]]:
        raise RecursionError("simulated malformed tree depth")

    monkeypatch.setattr(GenerationStore, "collect_garbage", _boom_gc)
    assert flow.run_step(first_step, rerun=True) == StateEnum.Success
    assert first_record["state"] == StateEnum.Success.value


def test_fork_then_rerun_gc_reclaims_retired_generation_without_affecting_fork(
    tmp_path: Path, minimal_ics55_pdk_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fork-then-rerun GC reclaims base's retired generation while keeping fork files intact."""
    monkeypatch.setattr(reflink_mod, "try_ficlone", lambda _src, _dst: False)
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    base_ws = create_workspace_from_spec(tmp_path / "ws_base", spec, bindings)
    base_flow = build_flow_for_workspace(base_ws)
    for rec in base_ws.flow.steps():
        rec["state"] = StateEnum.Success.value

    first = base_ws.flow.steps()[0]
    base_step_dir = base_ws.directory / first["directory"]
    base_store = GenerationStore(base_step_dir, first["name"])
    commit1 = _stage_and_commit_payloads(
        base_store,
        "gen1",
        {
            "output/design.v": b"golden_v1",
            "report/sta.rpt": b"sta_v1",
        },
    )
    assert project_generation_to_live(base_step_dir, commit1.generation_dir, commit1.manifest) == 2
    assert base_flow.save()
    create_engineering_snapshot(base_ws)

    # Fork ws_cont from ws_base: hardlinks base's projected report/output and generation inodes.
    cont_dir = tmp_path / "ws_cont"
    derive_workspace(base_ws.directory, cont_dir, reset_from_step="pre_floorplan")
    cont_report = cont_dir / first["directory"] / "report/sta.rpt"
    cont_gen_report = cont_dir / first["directory"] / ".generations/gen1/report/sta.rpt"
    assert cont_report.samefile(commit1.generation_dir / "report/sta.rpt")
    assert cont_gen_report.samefile(cont_report)
    assert (commit1.generation_dir / "report/sta.rpt").lstat().st_nlink == 4

    # Rerun synthesis in ws_base: unlink live hardlinks -> commit gen2 -> update ledger -> GC.
    assert unlink_shared_live_artifacts(base_step_dir) == 2
    assert (commit1.generation_dir / "report/sta.rpt").lstat().st_nlink == 3
    commit2 = _stage_and_commit_payloads(
        base_store,
        "gen2",
        {
            "output/design.v": b"golden_v2",
            "report/sta.rpt": b"sta_v2",
        },
    )
    assert project_generation_to_live(base_step_dir, commit2.generation_dir, commit2.manifest) == 2
    reset_step_record(first)
    first["state"] = StateEnum.Success.value
    assert base_flow.save()

    deleted, retained = GenerationStore(base_step_dir, first["name"]).collect_garbage()
    assert deleted == ["gen1"]
    assert retained == ["gen2"]
    assert not (base_store.generations_root / "gen1").exists()

    # Forked workspace retains full writable content (live + gen links owned solely by ws_cont).
    assert cont_report.read_bytes() == b"sta_v1"
    assert cont_report.lstat().st_nlink == 2
    assert cont_gen_report.samefile(cont_report)
    assert stat.S_IMODE(cont_report.lstat().st_mode) & 0o600 == 0o600
    assert (cont_dir / first["directory"] / "output/design.v").read_bytes() == b"golden_v1"

    # Security negative: root manifest hardlink MUST still abort GC, and gen2 stays intact!
    assert unlink_shared_live_artifacts(base_step_dir) == 2
    _stage_and_commit_payloads(
        base_store,
        "gen3",
        {"output/design.v": b"golden_v3", "report/sta.rpt": b"sta_v3"},
    )
    assert (base_store.generations_root / "gen2/output/design.v").read_bytes() == b"golden_v2"
    verify_published_generation_tree(
        base_store.generations_root / "gen2",
        "gen2",
        commit2.manifest,
        allow_shared_payload=True,
    )
    reset_step_record(first)
    first["state"] = StateEnum.Success.value
    assert base_flow.save()
    ext_manifest_link = tmp_path / "ext_manifest.json"
    os.link(base_store.generations_root / "gen2/artifact-manifest.v1.json", ext_manifest_link)
    with pytest.raises(GenerationCommitError) as exc:
        GenerationStore(base_step_dir, first["name"]).collect_garbage()
    assert exc.value.code == "workspace.revision_conflict"
    assert (base_store.generations_root / "gen2").is_dir()
