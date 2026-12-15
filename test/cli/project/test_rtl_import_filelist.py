"""Focused CLI RTL import regressions for filelist snapshots, aliases, and interrupt safety."""

import os
from pathlib import Path

import pytest

import chipcompiler.cli.project.rtl_import as rtl_import_module
from chipcompiler.cli.project.rtl_import import RtlImportError, import_project_rtl
from chipcompiler.utility import file as file_util
from chipcompiler.utility.filelist import parse_filelist, parse_incdir_directives
from chipcompiler.utility.rtl_inputs import rtl_input_files
from test.cli.project.test_rtl_import import _project


def test_import_filelist_uses_single_read_snapshot(tmp_path, monkeypatch):
    import stat

    project = tmp_path / "project"
    _project(project)
    src = tmp_path / "src"
    (src / "inc1").mkdir(parents=True)
    (src / "inc2").mkdir()
    (src / "inc1" / "h1.vh").write_text("`define H1 1\n", encoding="utf-8")
    (src / "inc2" / "h2.vh").write_text("`define H2 2\n", encoding="utf-8")
    (src / "a.v").write_text("module a; endmodule\n", encoding="utf-8")
    (src / "b.v").write_text("module b; endmodule\n", encoding="utf-8")
    fl = src / "design.f"
    fl.write_text("+incdir+inc1\na.v\n", encoding="utf-8")
    fl.chmod(0o600)

    real_parse_incdir = rtl_import_module.parse_incdir_content

    def mutate_after_first_read(raw_text: str) -> list[str]:
        # Replace filelist on disk with new content and broader 0644 mode mid-import;
        # import must publish both content and 0600 mode from the first open descriptor.
        fl.unlink()
        fl.write_text("+incdir+inc2\nb.v\n", encoding="utf-8")
        fl.chmod(0o644)
        return real_parse_incdir(raw_text)

    monkeypatch.setattr(rtl_import_module, "parse_incdir_content", mutate_after_first_read)
    result = import_project_rtl(str(project), filelist=str(fl))
    imported_fl = project / "rtl" / "design.f"
    assert result["rtl"] == ["rtl/a.v"]
    assert result["include_dirs"] == ["rtl/inc1"]
    assert parse_filelist(str(imported_fl)) == ["a.v"]
    assert parse_incdir_directives(str(imported_fl)) == ["inc1"]
    assert stat.S_IMODE(imported_fl.stat().st_mode) == 0o600


def test_import_filelist_propagates_unreadable_include_subtree(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _project(project)
    src = tmp_path / "src"
    (src / "inc" / "secret").mkdir(parents=True)
    (src / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (src / "inc" / "secret" / "h.vh").write_text("`define S 1\n", encoding="utf-8")
    fl = src / "design.f"
    fl.write_text("+incdir+inc\ntop.v\n", encoding="utf-8")

    real_scandir = os.scandir

    def deny_secret(path="."):
        if Path(path).name == "secret":
            raise PermissionError(f"denied: {path}")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", deny_secret)
    with pytest.raises(RtlImportError) as exc_info:
        import_project_rtl(str(project), filelist=str(fl))
    assert exc_info.value.code == "rtl_copy_failed"


def test_import_filelist_preserves_in_tree_directory_alias_for_hdl_includes(tmp_path):
    project = tmp_path / "project"
    _project(project)
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "defs.vh").write_text("`define ALIAS_OK 1\n", encoding="utf-8")
    (src / "alias").symlink_to("real", target_is_directory=True)
    (src / "top.v").write_text(
        '`include "alias/defs.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    fl = src / "design.f"
    fl.write_text("top.v\nalias/defs.vh\n", encoding="utf-8")

    result = import_project_rtl(str(project), filelist=str(fl))

    assert result["rtl"] == ["rtl/top.v", "rtl/alias/defs.vh"]
    assert (project / "rtl" / "alias" / "defs.vh").read_text(encoding="utf-8") == (
        "`define ALIAS_OK 1\n"
    )
    assert parse_filelist(str(project / "rtl" / "design.f")) == ["top.v", "alias/defs.vh"]
    assert rtl_input_files(str(project / "rtl" / "top.v"), filelist=False) == [
        str((project / "rtl" / "top.v").resolve()),
        str((project / "rtl" / "alias" / "defs.vh").resolve()),
    ]


def test_import_filelist_preserves_incdir_alias_and_caches_walk(tmp_path, monkeypatch):
    # Case 1: header is declared ONLY via `+incdir+alias` (not listed as a source);
    # `top.v` includes `"alias/defs.vh"` relative to itself.
    project = tmp_path / "project"
    _project(project)
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "defs.vh").write_text("`define INC_ALIAS 1\n", encoding="utf-8")
    (src / "alias").symlink_to("real", target_is_directory=True)
    (src / "top.v").write_text(
        '`include "alias/defs.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    fl = src / "design.f"
    fl.write_text("+incdir+alias\ntop.v\n", encoding="utf-8")

    result = import_project_rtl(str(project), filelist=str(fl))
    assert result["include_dirs"] == ["rtl/alias"]
    assert (project / "rtl" / "alias" / "defs.vh").read_text(encoding="utf-8") == (
        "`define INC_ALIAS 1\n"
    )
    assert parse_incdir_directives(str(project / "rtl" / "design.f")) == ["alias"]
    assert rtl_input_files(str(project / "rtl" / "top.v"), filelist=False) == [
        str((project / "rtl" / "top.v").resolve()),
        str((project / "rtl" / "alias" / "defs.vh").resolve()),
    ]

    # Case 2: listing both `+incdir+alias` and `+incdir+real` populates both destinations
    # while walking the underlying real directory only once.
    project2 = tmp_path / "project_both"
    _project(project2)
    fl_both = src / "both.f"
    fl_both.write_text("+incdir+alias\n+incdir+real\ntop.v\n", encoding="utf-8")
    walk_calls: list[Path] = []
    real_walk = rtl_import_module.walk_include_tree

    def count_walk(root_dir, **kwargs):
        walk_calls.append(Path(root_dir))
        return real_walk(root_dir, **kwargs)

    monkeypatch.setattr(rtl_import_module, "walk_include_tree", count_walk)
    result2 = import_project_rtl(str(project2), filelist=str(fl_both))
    assert result2["include_dirs"] == ["rtl/alias", "rtl/real"]
    assert (project2 / "rtl" / "alias" / "defs.vh").is_file()
    assert (project2 / "rtl" / "real" / "defs.vh").is_file()
    assert walk_calls == [(src / "real").resolve()]


@pytest.mark.parametrize("interrupt_target", ["demo.v", "ecc.toml", "project.json"])
def test_import_keyboard_interrupt_after_replace_restores_complete_project_state(
    tmp_path, monkeypatch, interrupt_target
):
    project = tmp_path / "project"
    _project(project)
    existing = project / "rtl" / "demo.v"
    existing.write_text("module old_demo; endmodule\n", encoding="utf-8")
    before_rtl_inode = existing.stat().st_ino
    before_toml = (project / "ecc.toml").read_bytes()
    before_manifest = (project / "project.json").read_bytes()

    source = tmp_path / "demo.v"
    source.write_text("module new_demo; endmodule\n", encoding="utf-8")

    real_replace = file_util.os.replace
    interrupted = False

    def interrupt_after_replace(src, dst, *args, **kwargs):
        nonlocal interrupted
        real_replace(src, dst, *args, **kwargs)
        if not interrupted and Path(dst).name == interrupt_target:
            interrupted = True
            raise KeyboardInterrupt(f"simulated interrupt after {interrupt_target}")

    monkeypatch.setattr(os, "replace", interrupt_after_replace)
    with pytest.raises(KeyboardInterrupt, match=f"simulated interrupt after {interrupt_target}"):
        import_project_rtl(str(project), verilog=(str(source),), force=True)

    assert interrupted is True
    assert existing.read_text(encoding="utf-8") == "module old_demo; endmodule\n"
    assert existing.stat().st_ino == before_rtl_inode
    assert (project / "ecc.toml").read_bytes() == before_toml
    assert (project / "project.json").read_bytes() == before_manifest
    assert sorted(p.name for p in (project / "rtl").iterdir()) == ["demo.v"]
    assert not [p for p in project.iterdir() if p.name.startswith((".ecc-", ".project.json."))]


@pytest.mark.parametrize("rename_stage", ["staging", "lock", "journal"])
def test_import_manifest_update_uses_pinned_project_dir_across_root_rename(
    tmp_path, monkeypatch, rename_stage
):
    import json
    from contextlib import contextmanager

    project = tmp_path / "project"
    _project(project)
    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n", encoding="utf-8")
    moved = tmp_path / "project_moved"
    renamed = False

    def _swap_project_root() -> None:
        nonlocal renamed
        renamed = True
        project.rename(moved)
        _project(project)
        (project / "project.json").write_text(
            '{"schema_version": 1, "base_design": {"origin_verilog": "DECOY"}}\n',
            encoding="utf-8",
        )

    if rename_stage == "staging":
        real_copy2 = rtl_import_module.shutil.copy2

        def rename_during_staging(src, dst, *args, **kwargs):
            res = real_copy2(src, dst, *args, **kwargs)
            if not renamed:
                _swap_project_root()
            return res

        monkeypatch.setattr(rtl_import_module.shutil, "copy2", rename_during_staging)
    elif rename_stage == "lock":
        real_lock = rtl_import_module.manifest_lock

        @contextmanager
        def rename_on_pinned_lock(root, *, blocking=True, dir_fd=None):
            with real_lock(root, blocking=blocking, dir_fd=dir_fd):
                if dir_fd is not None and not renamed:
                    _swap_project_root()
                yield

        monkeypatch.setattr(rtl_import_module, "manifest_lock", rename_on_pinned_lock)
    else:
        real_journal = file_util.PinnedDirectoryCache.journal_existing

        def rename_root_after_journal(self, dest, *, published):
            real_journal(self, dest, published=published)
            if not renamed and Path(dest).name == "project.json":
                _swap_project_root()

        monkeypatch.setattr(
            file_util.PinnedDirectoryCache, "journal_existing", rename_root_after_journal
        )

    import_project_rtl(str(project), verilog=(str(source),))

    assert renamed is True
    assert (moved / "rtl" / "demo.v").is_file()
    assert 'rtl = ["rtl/demo.v"]' in (moved / "ecc.toml").read_text(encoding="utf-8")
    moved_manifest = json.loads((moved / "project.json").read_text(encoding="utf-8"))
    decoy_manifest = json.loads((project / "project.json").read_text(encoding="utf-8"))
    assert moved_manifest["base_design"]["origin_verilog"] == "rtl/demo.v"
    assert decoy_manifest["base_design"]["origin_verilog"] == "DECOY"
    assert not (project / "rtl" / "demo.v").exists()


def test_import_rejects_dangling_manifest_lock_symlink_without_creating_target(tmp_path):
    project = tmp_path / "project"
    _project(project)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_target = outside / "created.lock"
    (project / ".manifest.lock").symlink_to(outside_target)
    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n", encoding="utf-8")

    with pytest.raises(RtlImportError) as exc_info:
        import_project_rtl(str(project), verilog=(str(source),))

    assert exc_info.value.code == "manifest_lock_failed"
    assert not outside_target.exists()


@pytest.mark.parametrize("reopen_via", ["config", "manifest"])
def test_import_crash_between_config_and_manifest_recovers_on_reopen(tmp_path, reopen_via):
    import json
    import subprocess
    import sys

    import chipcompiler
    from chipcompiler.cli.project.config import load_project_config
    from chipcompiler.project.import_journal import IMPORT_JOURNAL_FILENAME
    from chipcompiler.project.manifest import load_manifest

    project = tmp_path / "project"
    (project / "rtl").mkdir(parents=True)
    existing = project / "rtl" / "old_demo.v"
    existing.write_text("module old_demo; endmodule\n", encoding="utf-8")
    (project / "ecc.toml").write_text(
        '[design]\nname = "demo"\ntop = "demo"\nrtl = ["rtl/old_demo.v"]\n',
        encoding="utf-8",
    )
    (project / "project.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "demo",
                "design_name": "demo",
                "root_path": str(project),
                "base_design": {"rtl_list": ["rtl/old_demo.v"]},
                "workspaces": [],
            }
        ),
        encoding="utf-8",
    )
    before_toml = (project / "ecc.toml").read_bytes()
    before_manifest = (project / "project.json").read_bytes()

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src_old = src_dir / "old_demo.v"
    src_old.write_text("module replaced_demo; endmodule\n", encoding="utf-8")
    src_new = src_dir / "new_demo.v"
    src_new.write_text("module new_demo; endmodule\n", encoding="utf-8")

    repo_root = str(Path(chipcompiler.__file__).resolve().parent.parent)
    crash_script = (
        f"import os, sys; sys.path.insert(0, {repo_root!r})\n"
        "import chipcompiler.cli.project.rtl_import as mod\n"
        "mod.update_manifest_locked = lambda *a, **kw: os._exit(99)\n"
        f"mod.import_project_rtl({str(project)!r}, "
        f"verilog=({str(src_old)!r}, {str(src_new)!r}), force=True)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", crash_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 99
    # Confirm termination happened right at the config-to-manifest boundary.
    assert (project / IMPORT_JOURNAL_FILENAME).is_file()
    assert existing.read_text(encoding="utf-8") == "module replaced_demo; endmodule\n"
    assert (project / "rtl" / "new_demo.v").is_file()
    assert 'rtl = ["rtl/old_demo.v", "rtl/new_demo.v"]' in (project / "ecc.toml").read_text(
        encoding="utf-8"
    )
    assert (project / "project.json").read_bytes() == before_manifest

    if reopen_via == "config":
        cfg = load_project_config(str(project / "ecc.toml"))
        assert cfg.design_rtl == ["rtl/old_demo.v"]
    else:
        manifest = load_manifest(str(project))
        assert manifest.base_design["rtl_list"] == ["rtl/old_demo.v"]

    assert existing.read_text(encoding="utf-8") == "module old_demo; endmodule\n"
    assert not (project / "rtl" / "new_demo.v").exists()
    assert (project / "ecc.toml").read_bytes() == before_toml
    assert (project / "project.json").read_bytes() == before_manifest
    assert not (project / IMPORT_JOURNAL_FILENAME).exists()
    assert sorted(p.name for p in (project / "rtl").iterdir()) == ["old_demo.v"]
    assert not [p for p in project.iterdir() if p.name.startswith(".ecc-")]


def test_import_preserves_private_mode_on_symlinked_ecc_toml(tmp_path):
    import stat

    project = tmp_path / "project"
    _project(project)
    private_cfg = tmp_path / "private_ecc.toml"
    private_cfg.write_text((project / "ecc.toml").read_text(encoding="utf-8"), encoding="utf-8")
    private_cfg.chmod(0o600)
    (project / "ecc.toml").unlink()
    (project / "ecc.toml").symlink_to(private_cfg)

    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n", encoding="utf-8")
    import_project_rtl(str(project), verilog=(str(source),))

    assert stat.S_IMODE((project / "ecc.toml").stat().st_mode) == 0o600
    assert 'rtl = ["rtl/demo.v"]' in (project / "ecc.toml").read_text(encoding="utf-8")
