"""Focused CLI regressions for multi-entry RTL materialization and symlink preflight."""

import shutil
import tempfile
from pathlib import Path

import pytest

from chipcompiler.cli.project.config import ProjectConfig
from chipcompiler.cli.project.design_inputs import validate_entry_inputs
from chipcompiler.cli.project.run_prepare import _materialize_rtl_filelist
from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
from chipcompiler.utility.filelist import parse_filelist, parse_incdir_directives
from chipcompiler.utility.rtl_inputs import rtl_input_files


def test_multi_entry_materialized_filelist_preserves_quoted_plus_and_hash_paths(tmp_path):
    proj = tmp_path / "proj"
    inc_plus = proj / "a+b"
    inc_plus.mkdir(parents=True)
    (inc_plus / "defs.vh").write_text("`define PLUS 1\n", encoding="utf-8")
    (proj / "sub#1.v").write_text("module sub1; endmodule\n", encoding="utf-8")
    (proj / "top#1.v").write_text("module top1; endmodule\n", encoding="utf-8")
    (proj / "design.f").write_text('+incdir+"a+b"\n"sub#1.v"\n', encoding="utf-8")

    cfg = ProjectConfig(
        project_dir=str(proj),
        design_rtl=["design.f", "top#1.v"],
    )
    materialized = _materialize_rtl_filelist(cfg)
    assert not isinstance(materialized, str)
    try:
        workspace_dir = tmp_path / "ws"
        frozen = copy_filelist_with_sources(
            str(materialized.path), str(workspace_dir), filelist_plan=materialized
        )
    finally:
        shutil.rmtree(materialized.path.parent, ignore_errors=True)
    origin = workspace_dir / "origin"

    assert (origin / "a+b" / "defs.vh").is_file()
    assert (origin / "sub#1.v").is_file()
    assert (origin / "top#1.v").is_file()
    assert parse_incdir_directives(frozen) == ["a+b"]
    assert parse_filelist(frozen) == ["sub#1.v", "top#1.v"]


def test_cli_symlink_preflight_and_materialization_error_cleanup(tmp_path):
    vendor = tmp_path / "vendor"
    (vendor / "sub").mkdir(parents=True)
    (vendor / "top.v").write_text("module m; endmodule\n", encoding="utf-8")

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "link").symlink_to(vendor / "sub")
    filelist = proj / "design.f"
    filelist.write_text("link/../top.v\n", encoding="utf-8")

    # CLI preflight agrees with OS symlink resolution on link/../top.v.
    cfg = ProjectConfig(project_dir=str(proj), design_rtl=["design.f"])
    assert validate_entry_inputs(cfg, "synthesis") == []

    # Filenames with conflicting single and double quotes fail closed before writing
    # and clean up temporary materialization directories on error.
    bad_src = proj / "o'h\"#one.v"
    bad_src.write_text("module bad; endmodule\n", encoding="utf-8")
    bad_cfg = ProjectConfig(project_dir=str(proj), design_rtl=["design.f", bad_src.name])
    created_tmp_dirs: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def track_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created_tmp_dirs.append(path)
        return path

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tempfile, "mkdtemp", track_mkdtemp)
        with pytest.raises(ValueError, match="conflicting quotes"):
            _materialize_rtl_filelist(bad_cfg)
    assert len(created_tmp_dirs) == 1
    assert not Path(created_tmp_dirs[0]).exists()


def test_multi_entry_design_rtl_preserves_nested_header_and_directory_aliases(
    tmp_path, monkeypatch
):
    # Case 1: nested filelist in another directory via env var preserves leaf alias `alias.vh`.
    proj = tmp_path / "proj"
    (proj / "defs").mkdir(parents=True)
    (proj / "defs" / "real.vh").write_text("`define ALIAS_OK 1\n", encoding="utf-8")
    (proj / "alias.vh").symlink_to(proj / "defs" / "real.vh")
    (proj / "top.v").write_text('`include "alias.vh"\nmodule top; endmodule\n', encoding="utf-8")
    (proj / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")
    (proj / "design.f").write_text("top.v\nalias.vh\n", encoding="utf-8")
    monkeypatch.setenv("ECC_TEST_RTL_ROOT", str(proj))

    cfg = ProjectConfig(
        project_dir=str(tmp_path / "other"),
        design_rtl=["$ECC_TEST_RTL_ROOT/design.f", "$ECC_TEST_RTL_ROOT/extra.v"],
    )
    materialized = _materialize_rtl_filelist(cfg)
    try:
        ws_dir = tmp_path / "ws_leaf_alias"
        frozen = copy_filelist_with_sources(
            str(materialized.path), str(ws_dir), filelist_plan=materialized
        )
    finally:
        shutil.rmtree(materialized.path.parent, ignore_errors=True)
    origin = ws_dir / "origin"
    assert (origin / "alias.vh").read_text(encoding="utf-8") == "`define ALIAS_OK 1\n"
    assert parse_filelist(frozen) == ["top.v", "alias.vh", "extra.v"]
    assert rtl_input_files(str(origin / "top.v"), filelist=False) == [
        str((origin / "top.v").resolve()),
        str((origin / "alias.vh").resolve()),
    ]

    # Case 2: nested filelist with in-tree directory alias `alias/defs.vh` retains
    # `alias/defs.vh` through multi-entry materialization + freeze so HDL includes resolve.
    dir_proj = tmp_path / "dir_proj"
    (dir_proj / "real").mkdir(parents=True)
    (dir_proj / "real" / "defs.vh").write_text("`define DIR_ALIAS_OK 1\n", encoding="utf-8")
    (dir_proj / "alias").symlink_to("real", target_is_directory=True)
    (dir_proj / "top.v").write_text(
        '`include "alias/defs.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    (dir_proj / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")
    (dir_proj / "design.f").write_text("top.v\nalias/defs.vh\n", encoding="utf-8")

    dir_cfg = ProjectConfig(
        project_dir=str(dir_proj),
        design_rtl=["design.f", "extra.v"],
    )
    dir_materialized = _materialize_rtl_filelist(dir_cfg)
    try:
        ws_dir2 = tmp_path / "ws_dir_alias"
        frozen2 = copy_filelist_with_sources(
            str(dir_materialized.path), str(ws_dir2), filelist_plan=dir_materialized
        )
    finally:
        shutil.rmtree(dir_materialized.path.parent, ignore_errors=True)
    origin2 = ws_dir2 / "origin"
    assert (origin2 / "alias" / "defs.vh").read_text(encoding="utf-8") == "`define DIR_ALIAS_OK 1\n"
    assert parse_filelist(frozen2) == ["top.v", "alias/defs.vh", "extra.v"]
    assert rtl_input_files(str(origin2 / "top.v"), filelist=False) == [
        str((origin2 / "top.v").resolve()),
        str((origin2 / "alias" / "defs.vh").resolve()),
    ]


@pytest.mark.parametrize("source_spelling", ["relative", "absolute"])
@pytest.mark.parametrize("incdir_spelling", ["relative", "absolute"])
def test_multi_entry_nested_filelist_preserves_source_relative_incdir_prefix(
    tmp_path, source_spelling, incdir_spelling
):
    proj = tmp_path / "proj"
    (proj / "rtl" / "headers").mkdir(parents=True)
    (proj / "rtl" / "headers" / "defs.vh").write_text("`define NESTED_INC 1\n", encoding="utf-8")
    (proj / "rtl" / "top.v").write_text(
        '`include "headers/defs.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    src_arg = "top.v" if source_spelling == "relative" else str(proj / "rtl" / "top.v")
    inc_arg = "headers" if incdir_spelling == "relative" else str(proj / "rtl" / "headers")
    (proj / "rtl" / "design.f").write_text(f"+incdir+{inc_arg}\n{src_arg}\n", encoding="utf-8")
    (proj / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")

    cfg = ProjectConfig(project_dir=str(proj), design_rtl=["rtl/design.f", "extra.v"])
    materialized = _materialize_rtl_filelist(cfg)
    try:
        ws_dir = tmp_path / f"ws_nested_{source_spelling}_{incdir_spelling}"
        frozen = copy_filelist_with_sources(
            str(materialized.path), str(ws_dir), filelist_plan=materialized
        )
    finally:
        shutil.rmtree(materialized.path.parent, ignore_errors=True)
    origin = ws_dir / "origin"

    assert (origin / "rtl" / "headers" / "defs.vh").read_text(encoding="utf-8") == (
        "`define NESTED_INC 1\n"
    )
    assert parse_incdir_directives(frozen) == ["rtl/headers"]
    assert parse_filelist(frozen) == ["rtl/top.v", "extra.v"]
    assert rtl_input_files(str(origin / "rtl" / "top.v"), filelist=False) == [
        str((origin / "rtl" / "top.v").resolve()),
        str((origin / "rtl" / "headers" / "defs.vh").resolve()),
    ]


def test_multi_entry_workspace_deduplicates_incdir_sdc_and_rejects_filelist_header(
    tmp_path, monkeypatch
):
    from chipcompiler.data import OriginDesign, Workspace
    from chipcompiler.data.workspace import inputs as workspace_inputs
    from chipcompiler.data.workspace.inputs import persist_origin_inputs

    # Case 1: project-root `+incdir+.` containing the configured SDC deduplicates by
    # original inode without colliding with the temporary materialized filelist.
    proj = tmp_path / "proj_sdc"
    proj.mkdir()
    (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (proj / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")
    (proj / "design.f").write_text("+incdir+.\ntop.v\n", encoding="utf-8")
    sdc_path = proj / "timing.toml"
    sdc_path.write_text(
        'primary_clocks = "create_clock -name clk -period 10 [get_ports clk]"\n'
        'generated_clocks = ""\n'
        'clock_groups = ""\n'
        'io_constraints = ""\n'
        'timing_exceptions = ""\n',
        encoding="utf-8",
    )

    cfg = ProjectConfig(project_dir=str(proj), design_rtl=["design.f", "extra.v"])
    ws_dir = tmp_path / "ws_multi_sdc"
    origin = ws_dir / "origin"
    ws = Workspace(directory=ws_dir, design=OriginDesign(name="demo", top_module="top"))
    ws.pdk.sdc = sdc_path

    real_from_file = workspace_inputs.SdcInputs.from_file

    def unlink_live_sdc_after_parse(cls, path):
        parsed = real_from_file(path)
        sdc_path.unlink()
        return parsed

    monkeypatch.setattr(
        workspace_inputs.SdcInputs, "from_file", classmethod(unlink_live_sdc_after_parse)
    )
    materialized = _materialize_rtl_filelist(cfg)
    try:
        persist_origin_inputs(
            ws,
            origin,
            ws_dir,
            origin_def=None,
            origin_verilog=None,
            input_filelist=str(materialized.path),
            golden_verilog=None,
            filelist_plan=materialized,
        )
    finally:
        shutil.rmtree(materialized.path.parent, ignore_errors=True)
    assert "-period 10" in (origin / "timing.toml").read_text(encoding="utf-8")
    assert ws.parameters.data["frequency_max"] == 100.0

    # Case 2: an extensionless header named `filelist` under `+incdir+.` must fail as a
    # collision rather than silently substituting the generated RTL list as HDL.
    hdr_proj = tmp_path / "proj_filelist_hdr"
    hdr_proj.mkdir()
    (hdr_proj / "top.v").write_text(
        '`include "filelist"\nmodule top; endmodule\n', encoding="utf-8"
    )
    (hdr_proj / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")
    (hdr_proj / "filelist").write_text("`define HDR 1\n", encoding="utf-8")
    (hdr_proj / "design.f").write_text("+incdir+.\ntop.v\n", encoding="utf-8")
    hdr_cfg = ProjectConfig(project_dir=str(hdr_proj), design_rtl=["design.f", "extra.v"])
    hdr_materialized = _materialize_rtl_filelist(hdr_cfg)
    try:
        ws_collide = tmp_path / "ws_filelist_collide"
        with pytest.raises(ValueError, match="collides with published filelist"):
            copy_filelist_with_sources(
                str(hdr_materialized.path), str(ws_collide), filelist_plan=hdr_materialized
            )
        assert not (ws_collide / "origin").exists()
    finally:
        shutil.rmtree(hdr_materialized.path.parent, ignore_errors=True)


@pytest.mark.parametrize("source_spelling", ["relative", "absolute"])
@pytest.mark.parametrize("incdir_spelling", ["relative", "absolute"])
def test_multi_entry_nested_filelist_preserves_directory_symlink_alias_parity(
    tmp_path, source_spelling, incdir_spelling
):
    proj = tmp_path / "proj_alias"
    (proj / "sub" / "real").mkdir(parents=True)
    (proj / "sub" / "real" / "defs.vh").write_text("`define ALIAS_OK 1\n", encoding="utf-8")
    (proj / "sub" / "real" / "leaf.v").write_text("module leaf; endmodule\n", encoding="utf-8")
    (proj / "sub" / "top.v").write_text(
        '`include "alias/defs.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    (proj / "sub" / "alias").symlink_to(proj / "sub" / "real", target_is_directory=True)
    top_arg = "top.v" if source_spelling == "relative" else str(proj / "sub" / "top.v")
    leaf_arg = (
        "alias/leaf.v" if source_spelling == "relative" else str(proj / "sub" / "alias" / "leaf.v")
    )
    inc_arg = "alias" if incdir_spelling == "relative" else str(proj / "sub" / "alias")
    (proj / "sub" / "design.f").write_text(
        f"+incdir+{inc_arg}\n{top_arg}\n{leaf_arg}\n", encoding="utf-8"
    )
    (proj / "extra.v").write_text("module extra; endmodule\n", encoding="utf-8")

    cfg = ProjectConfig(project_dir=str(proj), design_rtl=["sub/design.f", "extra.v"])
    materialized = _materialize_rtl_filelist(cfg)
    try:
        ws_dir = tmp_path / f"ws_alias_{source_spelling}_{incdir_spelling}"
        frozen = copy_filelist_with_sources(
            str(materialized.path), str(ws_dir), filelist_plan=materialized
        )
    finally:
        shutil.rmtree(materialized.path.parent, ignore_errors=True)
    origin = ws_dir / "origin"

    assert (origin / "sub" / "alias" / "defs.vh").read_text(encoding="utf-8") == (
        "`define ALIAS_OK 1\n"
    )
    assert (origin / "sub" / "alias" / "leaf.v").is_file()
    assert parse_incdir_directives(frozen) == ["sub/alias"]
    assert parse_filelist(frozen) == ["sub/top.v", "sub/alias/leaf.v", "extra.v"]
    assert rtl_input_files(str(origin / "sub" / "top.v"), filelist=False) == [
        str((origin / "sub" / "top.v").resolve()),
        str((origin / "sub" / "alias" / "defs.vh").resolve()),
    ]


def test_multi_entry_materialization_preserves_nested_compiler_directives(tmp_path):
    proj = tmp_path / "proj_opts"
    (proj / "rtl" / "inc").mkdir(parents=True)
    (proj / "rtl" / "inc" / "defs.svh").write_text("`define OK 1\n", encoding="utf-8")
    (proj / "rtl" / "core.sv").write_text("module core; endmodule\n", encoding="utf-8")
    (proj / "rtl" / "design.f").write_text(
        "# FE handoff options\n+incdir+inc\n+define+FAST\n-G WIDTH=8\ncore.sv\n",
        encoding="utf-8",
    )
    (proj / "extra.sv").write_text("module extra; endmodule\n", encoding="utf-8")

    cfg = ProjectConfig(project_dir=str(proj), design_rtl=["rtl/design.f", "extra.sv"])
    materialized = _materialize_rtl_filelist(cfg)
    try:
        ws_dir = tmp_path / "ws_opts"
        frozen = copy_filelist_with_sources(
            str(materialized.path), str(ws_dir), filelist_plan=materialized
        )
    finally:
        shutil.rmtree(materialized.path.parent, ignore_errors=True)

    frozen_lines = Path(frozen).read_text(encoding="utf-8").splitlines()
    assert frozen_lines == [
        "+incdir+rtl/inc",
        "+define+FAST",
        "-G WIDTH=8",
        "rtl/core.sv",
        "extra.sv",
    ]
