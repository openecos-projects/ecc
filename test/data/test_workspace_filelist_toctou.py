"""TOCTOU, symlink-pinning, interrupt rollback, and SDC staging tests for workspace freezing."""

import os
from pathlib import Path

import pytest

from chipcompiler.data import OriginDesign, Workspace
from chipcompiler.data.workspace import filelist_copy
from chipcompiler.data.workspace import inputs as workspace_inputs
from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
from chipcompiler.data.workspace.inputs import persist_origin_inputs
from chipcompiler.utility import file as file_util


def test_publish_keyboard_interrupt_after_replace_restores_original(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.v").write_text("module a_new; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("a.v\n", encoding="utf-8")

    ws_dir = tmp_path / "ws_interrupt"
    origin = ws_dir / "origin"
    origin.mkdir(parents=True)
    target_a = origin / "a.v"
    target_a.write_text("module a_old; endmodule\n", encoding="utf-8")
    before_inode = target_a.stat().st_ino

    real_replace = file_util.os.replace
    interrupted = False

    def interrupt_right_after_replace(src, dst, *args, **kwargs):
        nonlocal interrupted
        real_replace(src, dst, *args, **kwargs)
        if not interrupted and Path(dst).name == target_a.name:
            interrupted = True
            raise KeyboardInterrupt("simulated ctrl-c after live rename")

    monkeypatch.setattr(file_util.os, "replace", interrupt_right_after_replace)
    with pytest.raises(KeyboardInterrupt, match="simulated ctrl-c"):
        copy_filelist_with_sources(str(fl), str(ws_dir))

    assert target_a.read_text(encoding="utf-8") == "module a_old; endmodule\n"
    assert target_a.stat().st_ino == before_inode
    assert sorted(p.name for p in origin.iterdir()) == ["a.v"]


def test_freeze_rejects_parent_swapped_to_symlink_between_plan_and_publish(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / "a.v").write_text("module a_new; endmodule\n", encoding="utf-8")
    (proj / "sub" / "b.v").write_text("module b_new; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("a.v\nsub/b.v\n", encoding="utf-8")

    # Case 1: existing origin/sub replaced with an outside symlink between plan and publish.
    ws_dir = tmp_path / "ws_toctou"
    origin = ws_dir / "origin"
    (origin / "sub").mkdir(parents=True)
    (origin / "a.v").write_text("module a_old; endmodule\n", encoding="utf-8")

    real_stage = filelist_copy.stage_filelist_freeze

    def swap_parent_during_staging(plan, stage_root, **kwargs):
        result = real_stage(plan, stage_root, **kwargs)
        (origin / "sub").rmdir()
        (origin / "sub").symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(filelist_copy, "stage_filelist_freeze", swap_parent_during_staging)
    with pytest.raises(OSError):
        copy_filelist_with_sources(str(fl), str(ws_dir))

    assert list(outside.iterdir()) == []
    assert (origin / "a.v").read_text(encoding="utf-8") == "module a_old; endmodule\n"

    # Case 2: previously absent workspace planted as an outside symlink before publish.
    ws_absent = tmp_path / "ws_absent"

    def plant_absent_ws_symlink(plan, stage_root, **kwargs):
        result = real_stage(plan, stage_root, **kwargs)
        ws_absent.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(filelist_copy, "stage_filelist_freeze", plant_absent_ws_symlink)
    with pytest.raises(OSError):
        copy_filelist_with_sources(str(fl), str(ws_absent))
    assert list(outside.iterdir()) == []

    # Case 3: destination parent changed *during* validation rejects conflicting identity.
    monkeypatch.setattr(filelist_copy, "stage_filelist_freeze", real_stage)
    val_proj = tmp_path / "val_proj"
    (val_proj / "sub").mkdir(parents=True)
    (val_proj / "sub" / "a.v").write_text("module a; endmodule\n", encoding="utf-8")
    (val_proj / "sub" / "b.v").write_text("module b; endmodule\n", encoding="utf-8")
    val_fl = val_proj / "design.f"
    val_fl.write_text("sub/a.v\nsub/b.v\n", encoding="utf-8")

    ws_mid = tmp_path / "ws_mid_val"
    mid_origin = ws_mid / "origin"
    (mid_origin / "sub").mkdir(parents=True)
    (mid_origin / "other").mkdir()
    real_validate = filelist_copy.validate_file_destination
    swapped = False

    def swap_mid_validation(dst, ctx, context):
        nonlocal swapped
        res = real_validate(dst, ctx, context)
        if not swapped and Path(dst).name == "a.v":
            swapped = True
            (mid_origin / "sub").rmdir()
            (mid_origin / "sub").symlink_to(mid_origin / "other", target_is_directory=True)
        return res

    monkeypatch.setattr(filelist_copy, "validate_file_destination", swap_mid_validation)
    with pytest.raises(ValueError, match="directory changed during validation"):
        copy_filelist_with_sources(str(val_fl), str(ws_mid))
    assert list((mid_origin / "other").iterdir()) == []

    # Case 4: previously validated allowed symlink whose target directory keeps its inode
    # but is moved outside origin/ between planning and publication is rejected.
    monkeypatch.setattr(filelist_copy, "validate_file_destination", real_validate)
    ws_moved = tmp_path / "ws_moved_target"
    moved_origin = ws_moved / "origin"
    (moved_origin / "real_sub").mkdir(parents=True)
    (moved_origin / "sub").symlink_to(moved_origin / "real_sub", target_is_directory=True)
    moved_outside = outside / "escaped_sub"

    def move_target_outside(plan, stage_root, **kwargs):
        res = real_stage(plan, stage_root, **kwargs)
        (moved_origin / "real_sub").rename(moved_outside)
        (moved_origin / "sub").unlink()
        (moved_origin / "sub").symlink_to(moved_outside, target_is_directory=True)
        return res

    monkeypatch.setattr(filelist_copy, "stage_filelist_freeze", move_target_outside)
    with pytest.raises(OSError, match="moved outside containment root"):
        copy_filelist_with_sources(str(val_fl), str(ws_moved))
    assert list(moved_outside.iterdir()) == []

    # Case 5: cached child directory moved outside origin/ after extra_dirs open and before publish.
    monkeypatch.setattr(filelist_copy, "stage_filelist_freeze", real_stage)
    inc_proj = tmp_path / "cached_inc_proj"
    (inc_proj / "inc").mkdir(parents=True)
    (inc_proj / "inc" / "h.vh").write_text("`define H 1\n", encoding="utf-8")
    (inc_proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    inc_fl = inc_proj / "design.f"
    inc_fl.write_text("+incdir+inc\ntop.v\n", encoding="utf-8")
    ws_cached = tmp_path / "ws_cached_move"
    cached_origin = ws_cached / "origin"
    (cached_origin / "inc").mkdir(parents=True)
    escaped_cached = outside / "cached_inc_escaped"
    real_ensure = file_util.PinnedDirectoryCache.ensure_dir
    moved_cached = False

    def move_cached_inc(self, directory):
        nonlocal moved_cached
        fd = real_ensure(self, directory)
        if not moved_cached and Path(directory) == cached_origin / "inc":
            moved_cached = True
            (cached_origin / "inc").rename(escaped_cached)
        return fd

    monkeypatch.setattr(file_util.PinnedDirectoryCache, "ensure_dir", move_cached_inc)
    with pytest.raises(OSError, match="cached publish directory moved"):
        copy_filelist_with_sources(str(inc_fl), str(ws_cached))
    assert list(escaped_cached.iterdir()) == []

    # Case 6: cached child directory renamed to another path *within* origin/ before publish.
    ws_in_root = tmp_path / "ws_cached_in_root"
    in_root_origin = ws_in_root / "origin"
    (in_root_origin / "inc").mkdir(parents=True)
    moved_in_root = False

    def rename_cached_inc_in_root(self, directory):
        nonlocal moved_in_root
        fd = real_ensure(self, directory)
        if not moved_in_root and Path(directory) == in_root_origin / "inc":
            moved_in_root = True
            (in_root_origin / "inc").rename(in_root_origin / "old-inc")
        return fd

    monkeypatch.setattr(file_util.PinnedDirectoryCache, "ensure_dir", rename_cached_inc_in_root)
    with pytest.raises(OSError, match="cached publish directory moved"):
        copy_filelist_with_sources(str(inc_fl), str(ws_in_root))
    assert list((in_root_origin / "old-inc").iterdir()) == []

    # Case 7: cached child directory renamed within origin/ and replaced by a fresh directory
    # at the original relative path (different inode) before publish.
    ws_replaced = tmp_path / "ws_cached_replaced"
    replaced_origin = ws_replaced / "origin"
    (replaced_origin / "inc").mkdir(parents=True)
    swapped_in_root = False

    def replace_cached_inc_in_root(self, directory):
        nonlocal swapped_in_root
        fd = real_ensure(self, directory)
        if not swapped_in_root and Path(directory) == replaced_origin / "inc":
            swapped_in_root = True
            (replaced_origin / "inc").rename(replaced_origin / "old-inc")
            (replaced_origin / "inc").mkdir()
        return fd

    monkeypatch.setattr(file_util.PinnedDirectoryCache, "ensure_dir", replace_cached_inc_in_root)
    with pytest.raises(
        OSError,
        match=r"cached publish directory moved|validated directory changed before publication",
    ):
        copy_filelist_with_sources(str(inc_fl), str(ws_replaced))
    assert list((replaced_origin / "old-inc").iterdir()) == []
    assert list((replaced_origin / "inc").iterdir()) == []


def test_origin_root_symlink_outside_workspace_is_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    top_v = proj / "top.v"
    top_v.write_text("module top; endmodule\n", encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("top.v\n", encoding="utf-8")

    # Case 1: filelist freeze rejects workspace/origin symlink pointing outside workspace.
    ws_fl = tmp_path / "ws_fl"
    ws_fl.mkdir()
    (ws_fl / "origin").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="outside workspace"):
        copy_filelist_with_sources(str(fl), str(ws_fl))
    assert list(outside.iterdir()) == []

    # Case 2: persist_origin_inputs without a filelist also rejects root symlink escape.
    ws_plain = tmp_path / "ws_plain"
    ws_plain.mkdir()
    origin_link = ws_plain / "origin"
    origin_link.symlink_to(outside, target_is_directory=True)
    prior_top = ws_plain / "prior.v"
    ws = Workspace(
        directory=ws_plain,
        design=OriginDesign(name="demo", top_module="top", origin_verilog=prior_top),
    )
    with pytest.raises(ValueError, match="outside workspace"):
        persist_origin_inputs(
            ws,
            origin_link,
            ws_plain,
            origin_def=None,
            origin_verilog=top_v,
            input_filelist=None,
            golden_verilog=None,
        )
    assert list(outside.iterdir()) == []
    assert ws.design.origin_verilog == prior_top


def test_persist_origin_inputs_stages_sdc_once_for_archive_and_parameters(tmp_path, monkeypatch):
    def _sdc_toml(period: int) -> str:
        return (
            f'primary_clocks = "create_clock -name clk -period {period} [get_ports clk]"\n'
            'generated_clocks = ""\n'
            'clock_groups = ""\n'
            'io_constraints = ""\n'
            'timing_exceptions = ""\n'
        )

    proj = tmp_path / "proj"
    (proj / "constraints").mkdir(parents=True)
    (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    sdc_path = proj / "constraints" / "timing.toml"
    sdc_path.write_text(_sdc_toml(10), encoding="utf-8")
    fl = proj / "design.f"
    fl.write_text("+incdir+constraints\ntop.v\n", encoding="utf-8")

    ws_dir = tmp_path / "ws_sdc"
    origin = ws_dir / "origin"
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="demo", top_module="top"))
    ws.pdk.sdc = sdc_path

    real_from_file = workspace_inputs.SdcInputs.from_file

    def remove_live_sdc_after_staging(cls, path):
        # Remove live SDC after staging + parsing; nested `+incdir+constraints` targets a
        # different destination (`origin/constraints/timing.toml`) and must still reuse the
        # staged copy by source identity instead of reopening the live path.
        parsed = real_from_file(path)
        sdc_path.unlink()
        return parsed

    monkeypatch.setattr(
        workspace_inputs.SdcInputs, "from_file", classmethod(remove_live_sdc_after_staging)
    )
    persist_origin_inputs(
        ws,
        origin,
        ws_dir,
        origin_def=None,
        origin_verilog=None,
        input_filelist=fl,
        golden_verilog=None,
    )

    archived_root = (origin / "timing.toml").read_text(encoding="utf-8")
    archived_nested = (origin / "constraints" / "timing.toml").read_text(encoding="utf-8")
    assert "-period 10" in archived_root
    assert archived_nested == archived_root
    assert ws.parameters.data["clock"] == "clk"
    assert ws.parameters.data["frequency_max"] == 100.0
    assert ws.pdk.sdc is None

    # Case 2: hard-linked SDC claimed via filelist `+incdir+.` and configured via another link
    # still reuses the staged copy by (st_dev, st_ino) even after an in-place edit.
    hl_proj = tmp_path / "hl_proj"
    hl_ext = tmp_path / "hl_ext"
    hl_proj.mkdir()
    hl_ext.mkdir()
    (hl_proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    hl_in_tree = hl_proj / "timing.toml"
    hl_in_tree.write_text(_sdc_toml(10), encoding="utf-8")
    hl_configured = hl_ext / "timing.toml"
    os.link(hl_in_tree, hl_configured)
    hl_fl = hl_proj / "design.f"
    hl_fl.write_text("+incdir+.\ntop.v\n", encoding="utf-8")

    ws_hl_dir = tmp_path / "ws_sdc_hardlink"
    hl_origin = ws_hl_dir / "origin"
    ws_hl = Workspace(directory=ws_hl_dir, design=OriginDesign(name="demo", top_module="top"))
    ws_hl.pdk.sdc = hl_configured

    def edit_hardlink_in_place(cls, path):
        parsed = real_from_file(path)
        hl_in_tree.write_text(_sdc_toml(20), encoding="utf-8")
        return parsed

    monkeypatch.setattr(
        workspace_inputs.SdcInputs, "from_file", classmethod(edit_hardlink_in_place)
    )
    persist_origin_inputs(
        ws_hl,
        hl_origin,
        ws_hl_dir,
        origin_def=None,
        origin_verilog=None,
        input_filelist=hl_fl,
        golden_verilog=None,
    )
    assert "-period 10" in (hl_origin / "timing.toml").read_text(encoding="utf-8")
    assert ws_hl.parameters.data["frequency_max"] == 100.0
