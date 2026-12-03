"""Hardening tests for workspace filelist freezing and origin persistence."""

import os
import stat
from pathlib import Path

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.workspace import filelist_copy
from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
from chipcompiler.data.workspace.inputs import persist_origin_inputs
from chipcompiler.utility import file as file_util
from chipcompiler.utility.filelist import parse_filelist, parse_incdir_directives


def test_persist_origin_inputs_preserves_existing_snapshot_on_copy_and_publish_errors(
    tmp_path, monkeypatch
):
    proj = tmp_path / "proj"
    proj.mkdir()
    new_def = proj / "demo.def"
    new_def.write_text("DESIGN new_demo ;\n", encoding="utf-8")
    new_top = proj / "top.v"
    new_top.write_text("module top_new; endmodule\n", encoding="utf-8")
    (proj / "a.v").write_text("module a_new; endmodule\n", encoding="utf-8")
    (proj / "b.v").write_text("module b_new; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("a.v\nb.v\n", encoding="utf-8")

    # Case 1: staging failure on b.v leaves pre-existing origin/ files and workspace untouched.
    ws_dir = tmp_path / "ws_stage_fail"
    origin = ws_dir / "origin"
    origin.mkdir(parents=True)
    (origin / "demo.def").write_text("DESIGN old_demo ;\n", encoding="utf-8")
    (origin / "top.v").write_text("module top_old; endmodule\n", encoding="utf-8")
    (origin / "a.v").write_text("module a_old; endmodule\n", encoding="utf-8")
    (origin / "design.f").write_text("a.v\n", encoding="utf-8")
    prior_def = origin / "prior.def"
    prior_top = origin / "prior.v"
    prior_fl = origin / "prior.f"
    ws = Workspace(
        directory=ws_dir,
        design=OriginDesign(
            name="demo",
            top_module="a",
            origin_def=prior_def,
            origin_verilog=prior_top,
            input_filelist=prior_fl,
        ),
    )

    real_copy2 = filelist_copy.shutil.copy2

    def fail_on_b(src, dst, *args, **kwargs):
        if Path(src).name == "b.v":
            raise PermissionError("cannot read b.v")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(filelist_copy.shutil, "copy2", fail_on_b)
    with pytest.raises(PermissionError, match="cannot read b.v"):
        persist_origin_inputs(
            ws,
            origin,
            ws_dir,
            origin_def=new_def,
            origin_verilog=new_top,
            input_filelist=fl,
            golden_verilog=None,
        )
    assert (origin / "demo.def").read_text(encoding="utf-8") == "DESIGN old_demo ;\n"
    assert (origin / "top.v").read_text(encoding="utf-8") == "module top_old; endmodule\n"
    assert (origin / "a.v").read_text(encoding="utf-8") == "module a_old; endmodule\n"
    assert (origin / "design.f").read_text(encoding="utf-8") == "a.v\n"
    assert ws.design.origin_def == prior_def
    assert ws.design.origin_verilog == prior_top
    assert ws.design.input_filelist == prior_fl

    # Case 2: publication failure on b.v rolls back demo.def, top.v, and a.v to their prior bytes.
    monkeypatch.setattr(filelist_copy.shutil, "copy2", real_copy2)
    real_replace = file_util.os.replace

    def fail_replace_b(src, dst, *args, **kwargs):
        if Path(dst).name == "b.v":
            raise OSError("replace b.v failed")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(file_util.os, "replace", fail_replace_b)
    with pytest.raises(OSError, match="replace b.v failed"):
        persist_origin_inputs(
            ws,
            origin,
            ws_dir,
            origin_def=new_def,
            origin_verilog=new_top,
            input_filelist=fl,
            golden_verilog=None,
        )
    assert (origin / "demo.def").read_text(encoding="utf-8") == "DESIGN old_demo ;\n"
    assert (origin / "top.v").read_text(encoding="utf-8") == "module top_old; endmodule\n"
    assert (origin / "a.v").read_text(encoding="utf-8") == "module a_old; endmodule\n"
    assert (origin / "design.f").read_text(encoding="utf-8") == "a.v\n"
    assert not (origin / "b.v").exists()
    assert sorted(p.name for p in origin.iterdir()) == ["a.v", "demo.def", "design.f", "top.v"]
    assert ws.design.origin_def == prior_def
    assert ws.design.origin_verilog == prior_top
    assert ws.design.input_filelist == prior_fl


def test_freeze_rejects_type_conflicts_destination_aliases_and_empty_incdir_collision(tmp_path):
    # Case 1: existing directory at origin/top.v and file at origin/rtl parent fail before copying.
    proj = tmp_path / "proj"
    (proj / "rtl").mkdir(parents=True)
    (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (proj / "rtl" / "sub.v").write_text("module sub; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("top.v\nrtl/sub.v\n", encoding="utf-8")

    ws_dir_conflict = tmp_path / "ws_dir_conflict"
    (ws_dir_conflict / "origin" / "top.v").mkdir(parents=True)
    with pytest.raises(ValueError, match="exists as a directory"):
        copy_filelist_with_sources(str(fl), str(ws_dir_conflict))
    assert not (ws_dir_conflict / "origin" / "top.v" / "top.v").exists()

    ws_parent_conflict = tmp_path / "ws_parent_conflict"
    (ws_parent_conflict / "origin").mkdir(parents=True)
    (ws_parent_conflict / "origin" / "rtl").write_text("blocker\n", encoding="utf-8")
    with pytest.raises(ValueError, match="parent exists as a file"):
        copy_filelist_with_sources(str(fl), str(ws_parent_conflict))
    assert not (ws_parent_conflict / "origin" / "top.v").exists()

    # Case 2: existing destination alias origin/b.v -> a.v rejects distinct inputs upfront.
    alias_proj = tmp_path / "alias_proj"
    alias_proj.mkdir()
    (alias_proj / "a.v").write_text("module a; endmodule\n", encoding="utf-8")
    (alias_proj / "b.v").write_text("module b; endmodule\n", encoding="utf-8")
    alias_fl = alias_proj / "design.f"
    alias_fl.write_text("a.v\nb.v\n", encoding="utf-8")
    ws_alias = tmp_path / "ws_dest_alias"
    (ws_alias / "origin").mkdir(parents=True)
    (ws_alias / "origin" / "b.v").symlink_to("a.v")
    with pytest.raises(ValueError, match="same destination"):
        copy_filelist_with_sources(str(alias_fl), str(ws_alias))

    # Case 3: symlinked filelist `design.f -> src/files.f` with empty `+incdir+design.f`
    # or `design.f/top.v` collides with published `origin/design.f`.
    src = tmp_path / "src"
    (src / "design.f").mkdir(parents=True)
    (src / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (src / "files.f").write_text("+incdir+design.f\ntop.v\n", encoding="utf-8")
    link_fl = tmp_path / "design.f"
    link_fl.symlink_to(src / "files.f")
    with pytest.raises(ValueError, match="collides with a required directory"):
        copy_filelist_with_sources(str(link_fl), str(tmp_path / "ws_empty_incdir_collision"))

    # Empty include directory without collision is created in origin/.
    empty_proj = tmp_path / "empty_proj"
    (empty_proj / "empty_inc").mkdir(parents=True)
    (empty_proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    empty_fl = empty_proj / "design.f"
    empty_fl.write_text("+incdir+empty_inc\ntop.v\n", encoding="utf-8")
    ws_empty = tmp_path / "ws_empty_inc"
    copy_filelist_with_sources(str(empty_fl), str(ws_empty))
    assert (ws_empty / "origin" / "empty_inc").is_dir()


def test_freeze_preserves_aliases_cr_endings_single_walk_and_pre_replace_mode(
    tmp_path, monkeypatch
):
    proj = tmp_path / "proj"
    (proj / "real" / "sub").mkdir(parents=True)
    (proj / "usr").mkdir()
    (proj / "inc").mkdir()
    (proj / "inc" / "h.vh").write_text("`define H 1\n", encoding="utf-8")
    (tmp_path / "ext_cr").mkdir()
    (tmp_path / "ext_cr" / "e.vh").write_text("`define E 1\n", encoding="utf-8")
    (proj / "real" / "defs.vh").write_text("`define SHARED 1\n", encoding="utf-8")
    (proj / "lib").symlink_to(proj / "real", target_is_directory=True)
    (proj / "usr" / "lib").symlink_to(proj / "real", target_is_directory=True)
    (proj / "inc_alias").symlink_to(proj / "inc", target_is_directory=True)
    fl = proj / "design.f"
    fl.write_bytes(
        b"+incdir+inc\r+incdir+inc_alias\r+incdir+../ext_cr\r"
        b"lib/sub/../defs.vh\rusr/lib/sub/../defs.vh\r"
    )
    fl.chmod(0o600)

    walk_calls: list[str] = []
    real_walk = filelist_copy.walk_include_tree

    def count_walk(root_dir, **kwargs):
        walk_calls.append(str(root_dir))
        # Replace filelist with a 0644 copy after single-fd read; frozen mode must stay 0600.
        if len(walk_calls) == 1:
            fl.unlink()
            fl.write_bytes(b"replaced.v\n")
            fl.chmod(0o644)
        return real_walk(root_dir, **kwargs)

    replace_modes: list[int] = []
    real_replace = file_util.os.replace

    def check_mode_before_replace(src, dst, *args, **kwargs):
        if Path(dst).name == "design.f":
            src_dir_fd = kwargs.get("src_dir_fd")
            st = os.stat(src, dir_fd=src_dir_fd) if src_dir_fd is not None else Path(src).stat()
            replace_modes.append(stat.S_IMODE(st.st_mode))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(filelist_copy, "walk_include_tree", count_walk)
    monkeypatch.setattr(file_util.os, "replace", check_mode_before_replace)

    ws_dir = tmp_path / "ws_aliases"
    frozen = copy_filelist_with_sources(str(fl), str(ws_dir))

    assert parse_incdir_directives(frozen) == ["inc", "inc_alias", "ext_cr"]
    assert parse_filelist(frozen) == ["lib/defs.vh", "usr/lib/defs.vh"]
    assert (ws_dir / "origin" / "ext_cr" / "e.vh").is_file()
    assert (ws_dir / "origin" / "lib" / "defs.vh").is_file()
    assert (ws_dir / "origin" / "usr" / "lib" / "defs.vh").is_file()
    # `inc` and `inc_alias` resolve to one real dir and must walk only once total.
    assert walk_calls == [str((proj / "inc").resolve()), str((tmp_path / "ext_cr").resolve())]
    assert replace_modes == [0o600]
    assert stat.S_IMODE(Path(frozen).stat().st_mode) == 0o600


def test_unreadable_include_subtree_propagates_error_in_freeze(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / "inc" / "secret").mkdir(parents=True)
    (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (proj / "inc" / "secret" / "h.vh").write_text("`define S 1\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("+incdir+inc\ntop.v\n", encoding="utf-8")

    real_scandir = os.scandir

    def deny_secret(path="."):
        if Path(path).name == "secret":
            raise PermissionError(f"denied: {path}")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", deny_secret)

    with pytest.raises(PermissionError, match="denied"):
        copy_filelist_with_sources(str(fl), str(tmp_path / "ws_denied"))


def test_freeze_rejects_merging_include_roots_and_allows_dot_incdir(tmp_path):
    proj = tmp_path / "proj"
    (proj / "first").mkdir(parents=True)
    (proj / "fallback").mkdir()
    (proj / "last").mkdir()
    (proj / "fallback" / "cfg.vh").write_text("`define CFG 1\n", encoding="utf-8")
    (proj / "last" / "cfg.vh").write_text("`define CFG 2\n", encoding="utf-8")
    (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("+incdir+first+fallback+last\ntop.v\n", encoding="utf-8")

    # Pre-existing symlink origin/last -> first would silently merge distinct include roots.
    ws_merge = tmp_path / "ws_merge"
    (ws_merge / "origin" / "first").mkdir(parents=True)
    (ws_merge / "origin" / "last").symlink_to(ws_merge / "origin" / "first")
    with pytest.raises(ValueError, match="distinct include directories"):
        copy_filelist_with_sources(str(fl), str(ws_merge))
    assert not (ws_merge / "origin" / "top.v").exists()

    # `+incdir+.` targeting origin_dir itself must succeed without failing parent validation.
    dot_proj = tmp_path / "dot_proj"
    dot_proj.mkdir()
    (dot_proj / "hdr.vh").write_text("`define HDR 1\n", encoding="utf-8")
    (dot_proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    dot_fl = dot_proj / "design.f"
    dot_fl.write_text("+incdir+.\ntop.v\n", encoding="utf-8")
    ws_dot = tmp_path / "ws_dot"
    copy_filelist_with_sources(str(dot_fl), str(ws_dot))
    assert (ws_dot / "origin" / "hdr.vh").read_text(encoding="utf-8") == "`define HDR 1\n"
    assert (ws_dot / "origin" / "top.v").read_text(encoding="utf-8") == "module top; endmodule\n"


def test_publish_rollback_failure_reports_and_retains_backup(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.v").write_text("module a_new; endmodule\n", encoding="utf-8")
    (proj / "b.v").write_text("module b_new; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("a.v\nb.v\n", encoding="utf-8")

    ws_dir = tmp_path / "ws_rollback_fail"
    origin = ws_dir / "origin"
    origin.mkdir(parents=True)
    (origin / "a.v").write_text("module a_old; endmodule\n", encoding="utf-8")

    real_replace = file_util.os.replace

    def fail_b_and_restore_a(src, dst, *args, **kwargs):
        src_name, dst_name = Path(src).name, Path(dst).name
        if dst_name == "b.v":
            raise OSError("disk full on b.v")
        if dst_name == "a.v" and src_name.startswith(".ecc-bak-"):
            raise OSError("restore denied")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(file_util.os, "replace", fail_b_and_restore_a)
    with pytest.raises(OSError, match=r"disk full on b\.v.*rollback failed.*backup retained"):
        copy_filelist_with_sources(str(fl), str(ws_dir))

    backups = [p for p in origin.iterdir() if p.name.startswith(".ecc-bak-")]
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "module a_old; endmodule\n"


def test_persist_origin_inputs_rejects_cross_role_collisions_and_deduplicates_identical(tmp_path):
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    top_a = dir_a / "top.v"
    top_a.write_text("module top_a; endmodule\n", encoding="utf-8")
    top_b = dir_b / "top.v"
    top_b.write_text("module top_b; endmodule\n", encoding="utf-8")
    fl = dir_b / "design.f"
    fl.write_text("top.v\n", encoding="utf-8")

    ws_dir = tmp_path / "ws_collision"
    origin = ws_dir / "origin"
    origin.mkdir(parents=True)
    (origin / "top.v").write_text("module top_prior; endmodule\n", encoding="utf-8")
    prior_top = origin / "prior.v"
    prior_fl = origin / "prior.f"
    ws = Workspace(
        directory=ws_dir,
        design=OriginDesign(
            name="demo", top_module="top", origin_verilog=prior_top, input_filelist=prior_fl
        ),
    )

    # Distinct top.v files in origin_verilog and input_filelist must be rejected upfront.
    with pytest.raises(ValueError, match="collides with another input"):
        persist_origin_inputs(
            ws,
            origin,
            ws_dir,
            origin_def=None,
            origin_verilog=top_a,
            input_filelist=fl,
            golden_verilog=None,
        )
    assert (origin / "top.v").read_text(encoding="utf-8") == "module top_prior; endmodule\n"
    assert not (origin / "design.f").exists()
    assert ws.design.origin_verilog == prior_top
    assert ws.design.input_filelist == prior_fl

    # Colliding with the rendered filelist destination is also rejected even for the same file.
    with pytest.raises(ValueError, match="collides with another input"):
        persist_origin_inputs(
            ws,
            origin,
            ws_dir,
            origin_def=None,
            origin_verilog=fl,
            input_filelist=fl,
            golden_verilog=None,
        )
    assert ws.design.origin_verilog == prior_top

    # Identical source shared by origin_verilog and input_filelist deduplicates cleanly.
    persist_origin_inputs(
        ws,
        origin,
        ws_dir,
        origin_def=None,
        origin_verilog=top_b,
        input_filelist=fl,
        golden_verilog=None,
    )
    assert (origin / "top.v").read_text(encoding="utf-8") == "module top_b; endmodule\n"
    assert ws.design.origin_verilog == origin / "top.v"
    assert ws.design.input_filelist == origin / "design.f"

    # Pre-existing leaf symlink origin/alias.v -> origin/top.v with filelist listing
    # alias.v (-> proj/top.v) and origin_verilog=proj/top.v must publish BOTH slots so
    # origin/top.v does not retain stale bytes when os.replace replaces origin/alias.v.
    alias_proj = tmp_path / "leaf_alias_proj"
    alias_proj.mkdir()
    fresh_top = alias_proj / "top.v"
    fresh_top.write_text("module top_fresh; endmodule\n", encoding="utf-8")
    (alias_proj / "alias.v").symlink_to(fresh_top)
    alias_fl = alias_proj / "design.f"
    alias_fl.write_text("alias.v\n", encoding="utf-8")

    ws_leaf = tmp_path / "ws_leaf_alias"
    leaf_origin = ws_leaf / "origin"
    leaf_origin.mkdir(parents=True)
    (leaf_origin / "top.v").write_text("module top_stale; endmodule\n", encoding="utf-8")
    (leaf_origin / "alias.v").symlink_to(leaf_origin / "top.v")
    ws2 = Workspace(directory=ws_leaf, design=OriginDesign(name="demo", top_module="top"))

    persist_origin_inputs(
        ws2,
        leaf_origin,
        ws_leaf,
        origin_def=None,
        origin_verilog=fresh_top,
        input_filelist=alias_fl,
        golden_verilog=None,
    )
    assert (leaf_origin / "alias.v").read_text(encoding="utf-8") == "module top_fresh; endmodule\n"
    assert (leaf_origin / "top.v").read_text(encoding="utf-8") == "module top_fresh; endmodule\n"
    assert ws2.design.origin_verilog == leaf_origin / "top.v"
