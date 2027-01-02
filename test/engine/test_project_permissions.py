"""Regression tests for umask-respecting writable project/workspace permissions (Phase 1 + 2)."""

import os
import stat
from pathlib import Path

import pytest

from chipcompiler.cli.core.inputs import InitInput, OutputOptions
from chipcompiler.cli.project.project_init import create_project
from chipcompiler.cli.project.rtl_import import import_project_rtl
from chipcompiler.data.workspace.config import save_workspace_config
from chipcompiler.data.workspace.config_overrides import apply_config_overrides
from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.project.manifest_write import write_manifest_if_absent
from chipcompiler.replay.storage import atomic_json
from chipcompiler.storage.generation.nfs import GenerationCommitError
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.storage.generation.verify import (
    copy_file_to_staging_nofollow,
    verify_artifact_entry_file,
    write_staged_bytes_nofollow,
)
from chipcompiler.utility.file import (
    default_dir_mode,
    default_file_mode,
    ensure_user_rw_mode,
)
from chipcompiler.utility.json import json_write


def _assert_all_user_writable(root: Path) -> None:
    for entry in [root, *sorted(root.rglob("*"))]:
        st = entry.lstat()
        if stat.S_ISLNK(st.st_mode):
            continue
        mode = stat.S_IMODE(st.st_mode)
        if stat.S_ISDIR(st.st_mode):
            assert mode & stat.S_IRWXU == stat.S_IRWXU, f"Dir not u+rwx: {entry} ({oct(mode)})"
        else:
            assert mode & (stat.S_IRUSR | stat.S_IWUSR) == (stat.S_IRUSR | stat.S_IWUSR), (
                f"File not u+rw: {entry} ({oct(mode)})"
            )


def test_generation_commit_and_abort_leave_zero_readonly_entries_and_preserve_integrity(
    tmp_path: Path, monkeypatch
):
    step_dir = tmp_path / "01_synthesis_yosys"
    store = GenerationStore(step_dir, "synthesis")

    old_umask = os.umask(0o002)
    try:
        assert default_file_mode() == 0o664
        assert default_dir_mode() == 0o775

        staging = store.prepare_staging("att_1")
        src = tmp_path / "readonly_src.v"
        src.write_bytes(b"module top; endmodule\n")
        src.chmod(0o444)
        copy_file_to_staging_nofollow(staging, ("output", "net.v"), src)
        write_staged_bytes_nofollow(staging, ("nested", "sub", "data.json"), b'{"ok": true}\n')

        res = store.commit_generation("att_1")

        # Committed staging dir is cleaned up; committed generation leaves zero 0o444/0o555/0o500.
        assert not staging.exists()
        _assert_all_user_writable(step_dir)
        assert stat.S_IMODE(res.generation_dir.lstat().st_mode) == 0o775
        assert stat.S_IMODE((res.generation_dir / "nested" / "sub").lstat().st_mode) == 0o775
        assert stat.S_IMODE((res.generation_dir / "output" / "net.v").lstat().st_mode) == 0o664

        # Orphaned legacy .staging/<committed> is pruned by GC while failed staging stays intact.
        legacy_orphan = store.prepare_staging("att_1")
        write_staged_bytes_nofollow(legacy_orphan, ("output", "net.v"), b"legacy")
        failed_attempt = store.prepare_staging("att_failed_quarantine")
        write_staged_bytes_nofollow(failed_attempt, ("markers.json",), b"{}")
        store.collect_garbage()
        assert not legacy_orphan.exists()
        assert (failed_attempt / "markers.json").is_file()

        # Integrity verification still detects content tampering and nlink > 1 hardlinks.
        entry = next(item for item in res.manifest.files if item.relative_path == "output/net.v")
        art = res.generation_dir / "output" / "net.v"
        verify_artifact_entry_file(res.generation_dir, "att_1", entry, require_sealed_inode=True)

        extra_link = tmp_path / "extra_link.v"
        os.link(art, extra_link)
        with pytest.raises(WorkspaceError) as exc_hl:
            verify_artifact_entry_file(
                res.generation_dir, "att_1", entry, require_sealed_inode=True
            )
        assert exc_hl.value.code == "workspace.revision_conflict"
        extra_link.unlink()

        art.write_bytes(b"module tampered; endmodule\n")
        with pytest.raises(WorkspaceError) as exc_tamper:
            verify_artifact_entry_file(
                res.generation_dir, "att_1", entry, require_sealed_inode=True
            )
        assert exc_tamper.value.code == "artifact.corrupt_or_stale"

        # Failed commit mid-seal STILL unfreezes staging directories (zero leftover 0o500).
        import chipcompiler.storage.generation.commit as commit_mod

        staging_fail = store.prepare_staging("att_fail")
        write_staged_bytes_nofollow(staging_fail, ("sub", "a.v"), b"data")
        monkeypatch.setattr(
            commit_mod,
            "build_sealed_assembly",
            lambda **_kw: (_ for _ in ()).throw(
                GenerationCommitError("workspace.revision_conflict", "injected failure")
            ),
        )
        with pytest.raises(GenerationCommitError):
            store.commit_generation("att_fail")
        monkeypatch.undo()
        assert stat.S_IMODE(staging_fail.lstat().st_mode) == 0o775
        assert stat.S_IMODE((staging_fail / "sub").lstat().st_mode) == 0o775
    finally:
        os.umask(old_umask)


def test_importing_readonly_sources_and_filelists_produces_user_rw_copies(tmp_path: Path):
    project = create_project(
        InitInput(name=str(tmp_path / "proj"), output=OutputOptions(), design_name="demo")
    )

    src_dir = tmp_path / "ext_rtl"
    inc_dir = src_dir / "inc"
    inc_dir.mkdir(parents=True)
    rtl_file = src_dir / "demo.v"
    hdr_file = inc_dir / "defs.vh"
    filelist = src_dir / "design.f"
    rtl_file.write_text("module demo; endmodule\n", encoding="utf-8")
    hdr_file.write_text("`define WIDTH 8\n", encoding="utf-8")
    filelist.write_text("+incdir+inc\ndemo.v\n", encoding="utf-8")
    rtl_file.chmod(0o444)
    hdr_file.chmod(0o444)
    filelist.chmod(0o444)
    inc_dir.chmod(0o555)
    try:
        import_project_rtl(str(project), filelist=str(filelist))
        _assert_all_user_writable(project / "rtl")
        assert stat.S_IMODE((project / "rtl" / "demo.v").stat().st_mode) == 0o644
        assert stat.S_IMODE((project / "rtl" / "design.f").stat().st_mode) == 0o644

        ws_dir = tmp_path / "ws"
        ws_dir.mkdir()
        frozen = copy_filelist_with_sources(str(filelist), str(ws_dir))
        assert frozen is not None
        _assert_all_user_writable(ws_dir / "origin")
        assert stat.S_IMODE(Path(frozen).stat().st_mode) == 0o644
    finally:
        inc_dir.chmod(0o755)
        rtl_file.chmod(0o644)
        hdr_file.chmod(0o644)
        filelist.chmod(0o644)


def test_project_init_json_write_and_state_writers_respect_umask(tmp_path: Path):
    old_umask = os.umask(0o022)
    try:
        project = create_project(
            InitInput(name=str(tmp_path / "proj_022"), output=OutputOptions(), design_name="demo")
        )
        assert stat.S_IMODE(project.stat().st_mode) == 0o755
        assert stat.S_IMODE((project / "project.json").stat().st_mode) == 0o644
        assert stat.S_IMODE((project / "ecc.toml").stat().st_mode) == 0o644

        json_path = tmp_path / "state.json"
        assert json_write(json_path, {"a": 1})
        assert stat.S_IMODE(json_path.stat().st_mode) == 0o644

        manifest_dir = tmp_path / "manifest_proj"
        manifest_dir.mkdir()
        assert write_manifest_if_absent(str(manifest_dir), {"schema_version": 1, "workspaces": []})
        assert stat.S_IMODE((manifest_dir / "project.json").stat().st_mode) == 0o644

        ws_dir = tmp_path / "ws_cfg"
        ws_dir.mkdir()
        assert save_workspace_config(
            ws_dir,
            {
                "design": "demo",
                "top_module": "demo",
                "pdk": "ics55",
                "clock": "clk",
                "frequency_max": 100,
            },
        )
        assert stat.S_IMODE((ws_dir / "home" / "params.toml").stat().st_mode) == 0o644

        cfg_json = ws_dir / "db.json"
        assert json_write(cfg_json, {"k": 1})
        apply_config_overrides({"db": cfg_json}, {"config_overrides": {"db": {"k": 2}}})
        assert stat.S_IMODE(cfg_json.stat().st_mode) == 0o644

        replay_file = tmp_path / "replay.json"
        atomic_json(replay_file, {"seq": 0})
        assert stat.S_IMODE(replay_file.stat().st_mode) == 0o644

        # ensure_user_rw_mode preserves private 0o600 while lifting 0o444 -> 0o644.
        assert ensure_user_rw_mode(0o600) == 0o600
        assert ensure_user_rw_mode(0o444) == 0o644
        assert ensure_user_rw_mode(0o555, is_dir=True) == 0o755
    finally:
        os.umask(old_umask)
