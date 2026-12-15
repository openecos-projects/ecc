"""Crash-recovery, lock-ownership, reader-synchronization, and durability tests for RTL imports."""

import errno
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

import chipcompiler
from chipcompiler.cli.project.config import load_project_config
from chipcompiler.cli.project.rtl_import import RtlImportError, import_project_rtl
from chipcompiler.project.import_journal import IMPORT_JOURNAL_FILENAME
from chipcompiler.project.locking import MANIFEST_LOCK_FILENAME
from chipcompiler.project.manifest import ManifestError, load_manifest
from chipcompiler.project.manifest_write import (
    build_manifest_document,
    manifest_workspace_entry,
    now_iso,
    update_manifest,
)
from chipcompiler.project.runtime_processes import (
    ProcessIdentity,
    build_runtime_entry,
    register_runtime_process,
    unregister_runtime_process,
)


def _init_project(project: Path) -> tuple[bytes, bytes]:
    (project / "rtl").mkdir(parents=True)
    (project / "baseline").mkdir()
    (project / "rtl" / "old_demo.v").write_text("module old_demo; endmodule\n", encoding="utf-8")
    (project / "ecc.toml").write_text(
        '[design]\nname = "demo"\ntop = "demo"\nrtl = ["rtl/old_demo.v"]\n',
        encoding="utf-8",
    )
    manifest = build_manifest_document(
        str(project),
        design_name="demo",
        base_design={"rtl_list": ["rtl/old_demo.v"]},
        workspace_id="baseline",
        workspace_path="baseline",
        start_step="synthesis",
        end_step="harden",
    )
    (project / "project.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return (project / "ecc.toml").read_bytes(), (project / "project.json").read_bytes()


def _crash_import_at_manifest(
    project: Path, sources: tuple[Path, ...], *, filelist: Path | None = None
) -> None:
    repo_root = str(Path(chipcompiler.__file__).resolve().parent.parent)
    if filelist is not None:
        call = f"mod.import_project_rtl({str(project)!r}, filelist={str(filelist)!r}, force=True)\n"
    else:
        src_tuple = ", ".join(repr(str(path)) for path in sources)
        call = f"mod.import_project_rtl({str(project)!r}, verilog=({src_tuple},), force=True)\n"
    script = (
        f"import os, sys; sys.path.insert(0, {repo_root!r})\n"
        "import chipcompiler.cli.project.rtl_import as mod\n"
        "mod.update_manifest_locked = lambda *a, **kw: os._exit(99)\n" + call
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 99, proc.stderr
    assert (project / IMPORT_JOURNAL_FILENAME).is_file()


def test_register_runtime_process_recovers_crashed_import_without_deadlock(tmp_path):
    project = tmp_path / "project"
    before_toml, _before_manifest = _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_old = src / "old_demo.v"
    src_old.write_text("module replaced_demo; endmodule\n", encoding="utf-8")
    src_new = src / "new_demo.v"
    src_new.write_text("module new_demo; endmodule\n", encoding="utf-8")

    _crash_import_at_manifest(project, (src_old, src_new))
    assert (project / "rtl" / "new_demo.v").is_file()

    run_id = str(uuid4())
    entry = build_runtime_entry(
        project,
        project / "baseline",
        run_id=run_id,
        runtime_id="rt-recovery",
        log_path=f"log/{run_id}.log",
        identity=ProcessIdentity(
            pid=os.getpid(),
            pgid=os.getpid(),
            process_start_id="100",
            boot_id="boot1",
            host_id="host1",
        ),
    )
    register_runtime_process(project, "baseline", entry)

    assert not (project / IMPORT_JOURNAL_FILENAME).exists()
    assert not (project / "rtl" / "new_demo.v").exists()
    assert (project / "rtl" / "old_demo.v").read_text(encoding="utf-8") == (
        "module old_demo; endmodule\n"
    )
    assert (project / "ecc.toml").read_bytes() == before_toml
    manifest = load_manifest(str(project))
    assert manifest.raw["runtime_processes"]["baseline"]["run_id"] == run_id

    assert unregister_runtime_process(project, "baseline", run_id) is True
    assert "baseline" not in load_manifest(str(project)).raw.get("runtime_processes", {})


def test_update_manifest_recovers_crashed_import_before_mutating(tmp_path):
    project = tmp_path / "project"
    before_toml, _before_manifest = _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_old = src / "old_demo.v"
    src_old.write_text("module replaced_demo; endmodule\n", encoding="utf-8")
    src_new = src / "new_demo.v"
    src_new.write_text("module new_demo; endmodule\n", encoding="utf-8")

    _crash_import_at_manifest(project, (src_old, src_new))

    def add_workspace(document: dict) -> None:
        document["workspaces"].append(
            manifest_workspace_entry(
                "ws_after_crash",
                name="after_crash",
                workspace_path="ws_after_crash",
                start_step="synthesis",
                end_step="harden",
                status="not_started",
                now=now_iso(),
            )
        )

    assert update_manifest(project, add_workspace) is True
    assert not (project / IMPORT_JOURNAL_FILENAME).exists()
    assert not (project / "rtl" / "new_demo.v").exists()
    assert (project / "rtl" / "old_demo.v").read_text(encoding="utf-8") == (
        "module old_demo; endmodule\n"
    )
    assert (project / "ecc.toml").read_bytes() == before_toml

    # Reopening via both config and manifest preserves the acknowledged workspace update.
    assert load_project_config(str(project / "ecc.toml")).design_rtl == ["rtl/old_demo.v"]
    reopened = load_manifest(str(project))
    assert reopened.find_workspace("ws_after_crash") is not None


def test_readers_wait_for_active_import_and_never_observe_uncommitted_config(tmp_path):
    project = tmp_path / "project"
    _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_new = src / "uncommitted.v"
    src_new.write_text("module uncommitted; endmodule\n", encoding="utf-8")
    paused_marker = tmp_path / "paused_after_config"
    release_marker = tmp_path / "release_crash"

    repo_root = str(Path(chipcompiler.__file__).resolve().parent.parent)
    script = (
        f"import os, sys, time; from pathlib import Path; sys.path.insert(0, {repo_root!r})\n"
        "import chipcompiler.cli.project.rtl_import as mod\n"
        "def pause_then_crash(*a, **kw):\n"
        f"    Path({str(paused_marker)!r}).write_text('ready', encoding='utf-8')\n"
        f"    while not Path({str(release_marker)!r}).exists():\n"
        "        time.sleep(0.01)\n"
        "    os._exit(99)\n"
        "mod.update_manifest_locked = pause_then_crash\n"
        f"mod.import_project_rtl({str(project)!r}, verilog=({str(src_new)!r},), force=True)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not paused_marker.exists():
            assert time.monotonic() < deadline, "child did not reach manifest boundary"
            assert child.poll() is None
            time.sleep(0.01)

        # Uncommitted ecc.toml is on disk while child still holds manifest_lock.
        assert 'rtl = ["rtl/uncommitted.v"]' in (project / "ecc.toml").read_text(encoding="utf-8")

        results: dict[str, object] = {}

        def read_cfg() -> None:
            results["cfg_rtl"] = load_project_config(str(project / "ecc.toml")).design_rtl

        def read_mf() -> None:
            results["mf_rtl"] = load_manifest(str(project)).base_design["rtl_list"]

        t1 = threading.Thread(target=read_cfg)
        t2 = threading.Thread(target=read_mf)
        t1.start()
        t2.start()
        time.sleep(0.08)
        # Both readers must still be blocked while the active import holds manifest_lock.
        assert t1.is_alive() and t2.is_alive()

        release_marker.write_text("go", encoding="utf-8")
        child.wait(timeout=10)
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert child.returncode == 99
        assert results["cfg_rtl"] == ["rtl/old_demo.v"]
        assert results["mf_rtl"] == ["rtl/old_demo.v"]
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_readers_work_on_readonly_project_directory(tmp_path):
    project = tmp_path / "ro_project"
    _init_project(project)
    # Case 1: read-only directory with NO .manifest.lock file.
    project.chmod(0o555)
    try:
        assert load_project_config(str(project / "ecc.toml")).design_rtl == ["rtl/old_demo.v"]
        assert load_manifest(str(project)).base_design["rtl_list"] == ["rtl/old_demo.v"]
        assert not (project / MANIFEST_LOCK_FILENAME).exists()
    finally:
        project.chmod(0o755)

    # Case 2: read-only directory WITH an existing .manifest.lock file.
    (project / MANIFEST_LOCK_FILENAME).write_text("", encoding="utf-8")
    project.chmod(0o555)
    try:
        assert load_project_config(str(project / "ecc.toml")).design_rtl == ["rtl/old_demo.v"]
        assert load_manifest(str(project)).base_design["rtl_list"] == ["rtl/old_demo.v"]
    finally:
        project.chmod(0o755)

    # Case 3: read-only directory WITH an incomplete journal refuses to serve uncommitted data.
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        (project / IMPORT_JOURNAL_FILENAME).write_text(
            '{"version": 1, "entries": [], "created_dirs": []}\n', encoding="utf-8"
        )
        project.chmod(0o555)
        try:
            with pytest.raises(OSError):
                load_project_config(str(project / "ecc.toml"))
            with pytest.raises(ManifestError):
                load_manifest(str(project))
        finally:
            project.chmod(0o755)


def test_recovery_retains_journal_when_rtl_dir_is_inaccessible(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 does not restrict root")
    project = tmp_path / "project"
    before_toml, before_manifest = _init_project(project)
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "new.v").write_text("module sub_new; endmodule\n", encoding="utf-8")
    fl = src / "design.f"
    fl.write_text("sub/new.v\n", encoding="utf-8")

    _crash_import_at_manifest(project, (), filelist=fl)
    sub_dir = project / "rtl" / "sub"
    assert (sub_dir / "new.v").is_file()

    sub_dir.chmod(0o000)
    try:
        with pytest.raises(OSError, match="import recovery failed"):
            load_project_config(str(project / "ecc.toml"))
        with pytest.raises(ManifestError, match="import recovery failed"):
            load_manifest(str(project))
        assert (project / IMPORT_JOURNAL_FILENAME).is_file()
    finally:
        sub_dir.chmod(0o755)

    # Once directory access returns, recovery completes and removes the journal.
    assert load_project_config(str(project / "ecc.toml")).design_rtl == ["rtl/old_demo.v"]
    assert not (sub_dir / "new.v").exists()
    assert not sub_dir.exists()
    assert (project / "ecc.toml").read_bytes() == before_toml
    assert (project / "project.json").read_bytes() == before_manifest
    assert not (project / IMPORT_JOURNAL_FILENAME).exists()


def _jentry(rel_path: str, bak: str | None = None, dev: int | None = None, ino: int | None = None):
    return {"rel_path": rel_path, "backup_name": bak, "backup_dev": dev, "backup_ino": ino}


@pytest.mark.parametrize(
    "payload",
    [
        # Missing backup_name key must never default to None and unlink target.
        {"version": 1, "entries": [{"rel_path": "rtl/old_demo.v"}], "created_dirs": []},
        # Non-generated backup filename must be rejected.
        {
            "version": 1,
            "entries": [_jentry("rtl/old_demo.v", "ecc.toml", 1, 2)],
            "created_dirs": [],
        },
        # Duplicate destination entries must be rejected.
        {
            "version": 1,
            "entries": [_jentry("rtl/old_demo.v"), _jentry("rtl/old_demo.v")],
            "created_dirs": [],
        },
        # Reserved control file target must be rejected.
        {"version": 1, "entries": [_jentry(".manifest.lock")], "created_dirs": []},
        # Metadata deletion entry (backup_name=None for ecc.toml) must be rejected.
        {"version": 1, "entries": [_jentry("ecc.toml")], "created_dirs": []},
        # Absolute path must be rejected before any mutation.
        {"version": 1, "entries": [_jentry("/tmp/victim")], "created_dirs": []},
        # Mixed journal with valid entry + embedded NUL rejects without mutating earlier entries.
        {
            "version": 1,
            "entries": [_jentry("rtl/a\x00b"), _jentry("rtl/old_demo.v")],
            "created_dirs": [],
        },
    ],
)
def test_malformed_import_journal_rejected_without_mutating_project(tmp_path, payload):
    project = tmp_path / "project"
    before_toml, before_manifest = _init_project(project)
    journal_path = project / IMPORT_JOURNAL_FILENAME
    raw_journal = json.dumps(payload) + "\n"
    journal_path.write_text(raw_journal, encoding="utf-8")

    with pytest.raises(OSError, match="corrupt import recovery journal"):
        load_project_config(str(project / "ecc.toml"))
    with pytest.raises(ManifestError, match="corrupt import recovery journal"):
        load_manifest(str(project))

    assert (project / "rtl" / "old_demo.v").read_text(encoding="utf-8") == (
        "module old_demo; endmodule\n"
    )
    assert (project / "ecc.toml").read_bytes() == before_toml
    assert (project / "project.json").read_bytes() == before_manifest
    assert journal_path.read_text(encoding="utf-8") == raw_journal


def test_import_syncs_backups_files_and_nested_dirs_and_propagates_fsync_failure(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    before_toml, before_manifest = _init_project(project)
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "inc").mkdir()
    (src / "sub" / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (src / "inc" / "defs.vh").write_text("`define D 1\n", encoding="utf-8")
    fl = src / "design.f"
    fl.write_text("+incdir+inc\nsub/top.v\n", encoding="utf-8")

    root_st = project.stat()
    toml_st = (project / "ecc.toml").stat()
    toml_bak_id = (toml_st.st_dev, toml_st.st_ino)
    synced_inodes: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def record_fsync(fd: int) -> None:
        st = os.fstat(fd)
        synced_inodes.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_fsync)
    import_project_rtl(str(project), filelist=str(fl), force=True)

    sub_st = (project / "rtl" / "sub").stat()
    inc_st = (project / "rtl" / "inc").stat()
    assert toml_bak_id in synced_inodes
    assert (root_st.st_dev, root_st.st_ino) in synced_inodes
    assert (sub_st.st_dev, sub_st.st_ino) in synced_inodes
    assert (inc_st.st_dev, inc_st.st_ino) in synced_inodes

    # Inject a pre-commit directory fsync failure after update_manifest_locked; import must
    # fail explicitly and roll back all live files without discarding the error.
    project2 = tmp_path / "project_fail"
    before_toml2, before_manifest2 = _init_project(project2)
    fail_armed = False
    import chipcompiler.cli.project.rtl_import as rtl_import_module

    real_update = rtl_import_module.update_manifest_locked

    def arm_fsync_failure(*args, **kwargs):
        nonlocal fail_armed
        ok = real_update(*args, **kwargs)
        fail_armed = True
        return ok

    def fail_commit_dir_fsync(fd: int) -> None:
        nonlocal fail_armed
        if fail_armed:
            fail_armed = False
            raise OSError(errno.EIO, "simulated pre-commit dir fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(rtl_import_module, "update_manifest_locked", arm_fsync_failure)
    monkeypatch.setattr(os, "fsync", fail_commit_dir_fsync)
    with pytest.raises(RtlImportError) as exc_info:
        import_project_rtl(str(project2), filelist=str(fl), force=True)

    assert exc_info.value.code == "manifest_update_failed"
    assert (project2 / "ecc.toml").read_bytes() == before_toml2
    assert (project2 / "project.json").read_bytes() == before_manifest2
    assert not (project2 / "rtl" / "sub").exists()
    assert not (project2 / IMPORT_JOURNAL_FILENAME).exists()


def test_rollback_and_replay_sync_nested_dirs_and_retain_journal_on_sync_error(
    tmp_path, monkeypatch
):
    import chipcompiler.cli.project.rtl_import as rtl_import_module

    # Case 1: Live rollback failure when nested RTL parent fsync fails must RETAIN journal.
    project = tmp_path / "project_rb"
    _init_project(project)
    (project / "rtl" / "sub").mkdir(parents=True)
    (project / "rtl" / "sub" / "a.v").write_text("module old_a; endmodule\n", encoding="utf-8")
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.v").write_text("module new_a; endmodule\n", encoding="utf-8")
    fl = src / "design.f"
    fl.write_text("sub/a.v\n", encoding="utf-8")

    sub_st = (project / "rtl" / "sub").stat()
    sub_id = (sub_st.st_dev, sub_st.st_ino)
    real_fsync = os.fsync
    fail_rollback_sync = False

    def fail_manifest(_root, _mut, **_kw):
        nonlocal fail_rollback_sync
        fail_rollback_sync = True
        return False

    def intercept_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if fail_rollback_sync and (st.st_dev, st.st_ino) == sub_id:
            raise OSError(errno.EIO, "simulated nested dir rollback fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(rtl_import_module, "update_manifest_locked", fail_manifest)
    monkeypatch.setattr(os, "fsync", intercept_fsync)
    with pytest.raises(RtlImportError, match="rollback failed"):
        import_project_rtl(str(project), filelist=str(fl), force=True)
    assert (project / IMPORT_JOURNAL_FILENAME).is_file()

    # Case 2: Replay retry after a failed nested dir fsync still syncs rtl/sub before clearing.
    fail_rollback_sync = False
    retry_synced_ids: list[tuple[int, int]] = []

    def track_retry_fsync(fd: int) -> None:
        st = os.fstat(fd)
        retry_synced_ids.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", track_retry_fsync)
    assert load_project_config(str(project / "ecc.toml")).design_rtl == ["rtl/old_demo.v"]
    assert sub_id in retry_synced_ids
    assert not (project / IMPORT_JOURNAL_FILENAME).exists()
    assert (project / "rtl" / "sub" / "a.v").read_text(encoding="utf-8") == (
        "module old_a; endmodule\n"
    )


def test_interrupt_after_journal_unlink_preserves_committed_import(tmp_path, monkeypatch):
    import chipcompiler.project.import_journal as journal_module

    project = tmp_path / "project"
    _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_new = src / "committed.v"
    src_new.write_text("module committed; endmodule\n", encoding="utf-8")

    real_unlink = journal_module.os.unlink
    real_fsync = os.fsync
    root_st = project.stat()
    root_id = (root_st.st_dev, root_st.st_ino)
    events: list[str] = []
    interrupted = False

    def interrupt_after_journal_unlink(path, *args, **kwargs):
        nonlocal interrupted
        real_unlink(path, *args, **kwargs)
        if path == IMPORT_JOURNAL_FILENAME:
            events.append("unlink_journal")
            if not interrupted:
                interrupted = True
                raise KeyboardInterrupt("ctrl-c right after commit unlink")
        elif isinstance(path, str) and path.startswith(".ecc-bak-"):
            events.append("unlink_backup")

    def track_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if interrupted and (st.st_dev, st.st_ino) == root_id:
            events.append("fsync_root")
        real_fsync(fd)

    monkeypatch.setattr(journal_module.os, "unlink", interrupt_after_journal_unlink)
    monkeypatch.setattr(os, "fsync", track_fsync)
    with pytest.raises(KeyboardInterrupt, match="ctrl-c right after commit unlink"):
        import_project_rtl(str(project), verilog=(str(src_new),), force=True)

    assert events[:2] == ["unlink_journal", "fsync_root"]
    assert "unlink_backup" in events[2:]
    assert not (project / IMPORT_JOURNAL_FILENAME).exists()
    assert (project / "rtl" / "committed.v").read_text(encoding="utf-8") == (
        "module committed; endmodule\n"
    )
    assert load_project_config(str(project / "ecc.toml")).design_rtl == ["rtl/committed.v"]
    assert load_manifest(str(project)).base_design["rtl_list"] == ["rtl/committed.v"]
    assert not [p for p in project.iterdir() if p.name.startswith(".ecc-")]


def test_replay_rejects_swapped_backup_inode_and_unowned_destinations_and_allows_user_dotfile(
    tmp_path,
):
    # Case 1: Swapped backup inode is rejected without installing the wrong file.
    project = tmp_path / "project_swap"
    _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_new = src / "new.v"
    src_new.write_text("module new; endmodule\n", encoding="utf-8")
    _crash_import_at_manifest(project, (src_new,))

    journal = json.loads((project / IMPORT_JOURNAL_FILENAME).read_text(encoding="utf-8"))
    toml_entry = next(item for item in journal["entries"] if item["rel_path"] == "ecc.toml")
    bak_path = project / toml_entry["backup_name"]
    replacement = project / "tampered.tmp"
    replacement.write_text('[design]\nname = "tampered"\n', encoding="utf-8")
    replacement.replace(bak_path)

    with pytest.raises(OSError, match="inode does not match"):
        load_project_config(str(project / "ecc.toml"))
    assert (project / IMPORT_JOURNAL_FILENAME).is_file()
    assert "tampered" not in (project / "ecc.toml").read_text(encoding="utf-8")

    # Case 2: Journal targeting an unowned workspace file is rejected without unlinking it.
    project_ws = tmp_path / "project_ws"
    _init_project(project_ws)
    ws_out = project_ws / "baseline" / "result.def"
    ws_out.write_text("DESIGN keep ;\n", encoding="utf-8")
    (project_ws / IMPORT_JOURNAL_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "rel_path": "baseline/result.def",
                        "backup_name": None,
                        "backup_dev": None,
                        "backup_ino": None,
                    }
                ],
                "created_dirs": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="outside owned subtrees"):
        load_manifest(str(project_ws))
    assert ws_out.read_text(encoding="utf-8") == "DESIGN keep ;\n"

    # Case 3: User header `.ecc-new-header.vh` under rtl/ imports and recovers cleanly.
    project_hdr = tmp_path / "project_hdr"
    before_toml, before_manifest = _init_project(project_hdr)
    hdr_src = tmp_path / "hdr_src"
    (hdr_src / "inc").mkdir(parents=True)
    (hdr_src / "inc" / ".ecc-new-header.vh").write_text("`define HDR 1\n", encoding="utf-8")
    (hdr_src / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    hdr_fl = hdr_src / "design.f"
    hdr_fl.write_text("+incdir+inc\ntop.v\n", encoding="utf-8")

    _crash_import_at_manifest(project_hdr, (), filelist=hdr_fl)
    assert (project_hdr / "rtl" / "inc" / ".ecc-new-header.vh").is_file()
    assert load_project_config(str(project_hdr / "ecc.toml")).design_rtl == ["rtl/old_demo.v"]
    assert not (project_hdr / "rtl" / "inc").exists()
    assert (project_hdr / "ecc.toml").read_bytes() == before_toml
    assert (project_hdr / "project.json").read_bytes() == before_manifest


def test_workspace_fork_no_wait_returns_busy_immediately_during_active_import(tmp_path):
    from chipcompiler.cli import main as cli_main

    project = tmp_path / "project"
    _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_new = src / "slow.v"
    src_new.write_text("module slow; endmodule\n", encoding="utf-8")
    locked_marker = tmp_path / "import_locked"
    release_marker = tmp_path / "import_release"

    repo_root = str(Path(chipcompiler.__file__).resolve().parent.parent)
    script = (
        f"import sys, time; from pathlib import Path; sys.path.insert(0, {repo_root!r})\n"
        "from chipcompiler.project.manifest_write import manifest_lock\n"
        f"with manifest_lock({str(project)!r}):\n"
        f"    Path({str(locked_marker)!r}).write_text('locked', encoding='utf-8')\n"
        f"    while not Path({str(release_marker)!r}).exists():\n"
        "        time.sleep(0.01)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not locked_marker.exists():
            assert time.monotonic() < deadline
            assert child.poll() is None
            time.sleep(0.01)

        started = time.monotonic()
        rc = cli_main.run(
            [
                "workspace",
                "fork",
                "baseline",
                "branch1",
                "--project",
                str(project),
                "--no-wait",
                "--plain",
            ]
        )
        elapsed = time.monotonic() - started
        assert rc == 20
        assert elapsed < 3.0
    finally:
        release_marker.write_text("done", encoding="utf-8")
        child.wait(timeout=10)


def test_failed_backup_fsync_cleans_hardlink_and_absolute_symlink_sdc_resolves(
    tmp_path, monkeypatch
):
    from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE

    # Case 1: Failed fsync on a hard-linked backup unlinks the candidate instead of stranding it.
    project = tmp_path / "project_bak"
    _init_project(project)
    src = tmp_path / "src"
    src.mkdir()
    src_new = src / "old_demo.v"
    src_new.write_text("module new_demo; endmodule\n", encoding="utf-8")
    old_st = (project / "rtl" / "old_demo.v").stat()
    old_id = (old_st.st_dev, old_st.st_ino)
    real_fsync = os.fsync

    def fail_backup_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == old_id:
            raise OSError(errno.EIO, "backup fsync failed")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_backup_fsync)
    with pytest.raises(RtlImportError):
        import_project_rtl(str(project), verilog=(str(src_new),), force=True)
    assert not [p for p in (project / "rtl").iterdir() if p.name.startswith(".ecc-")]

    # Case 2: Absolute SDC path traversing a directory symlink + `..` follows OS semantics.
    monkeypatch.setattr(os, "fsync", real_fsync)
    vendor = tmp_path / "vendor"
    (vendor / "sub").mkdir(parents=True)
    (vendor / "clock.sdc").write_text(
        SDC_INPUT_TEMPLATE.replace("[get_ports clk]", "[get_ports ext_clk]"), encoding="utf-8"
    )
    proj_sdc = tmp_path / "project_sdc"
    proj_sdc.mkdir()
    (proj_sdc / "link").symlink_to(vendor / "sub", target_is_directory=True)
    (proj_sdc / "ecc.toml").write_text(
        f'[design]\nname = "demo"\ntop = "demo"\nsdc = "{proj_sdc}/link/../clock.sdc"\n',
        encoding="utf-8",
    )
    cfg = load_project_config(str(proj_sdc / "ecc.toml"))
    assert cfg._timing_input_error is None
    assert cfg.design_clock_port == "ext_clk"
