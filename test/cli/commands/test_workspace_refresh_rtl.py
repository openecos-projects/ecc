"""Synthesis must consume the frozen RTL after a managed workspace refresh."""

import shutil
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import load_workspace
from chipcompiler.tools.yosys.builder import build_step, generate_global_var_tcl
from chipcompiler.utility.filelist import parse_filelist


@pytest.fixture
def project(tmp_path, minimal_ics55_pdk_factory):
    root = tmp_path / "npc"
    pdk = minimal_ics55_pdk_factory(tmp_path / "pdk")
    assert cli_main.run(["init", str(root)]) == 0
    options = ["--project", str(root)]
    assert cli_main.run(["project", "set", "pdk.root", str(pdk), *options]) == 0
    assert cli_main.run(["project", "set", "flow.preset", "syn_sta", *options]) == 0
    rtl = root / "rtl"
    rtl.mkdir()
    (rtl / "npc.v").write_text("module npc(input clk); endmodule\n")
    return root


def _create(project, *sources):
    options = ["--project", str(project)]
    assert cli_main.run(["project", "set", "design.rtl", *sources, *options]) == 0
    assert cli_main.run(["workspace", "create", "default", *options]) == 0


def _refresh_and_reopen(project):
    assert cli_main.run(["workspace", "refresh", "default", "--project", str(project)]) == 0
    (project / "rtl").rename(project / "offline")
    workspace = load_workspace(project / "default")
    step = build_step(workspace, "synthesis", None, workspace.design.origin_verilog)
    return workspace, generate_global_var_tcl(workspace, step)


def test_refresh_freezes_relative_filelist_and_regenerates_tcl(project):
    rtl = project / "rtl"
    (rtl / "core").mkdir()
    sources = [f"core/unit{i}.v" for i in range(6)] + ["npc.v"]
    for i, source in enumerate(sources[:-1]):
        (rtl / source).write_text(f"module unit{i}; endmodule\n")
    filelist = rtl / "filelist.f"
    filelist.write_text("npc.v\n")
    _create(project, "rtl/filelist.f")
    filelist.write_text("\n".join(sources) + "\n")

    workspace, tcl = _refresh_and_reopen(project)
    origin = project / "default" / "origin"
    assert workspace.parameters.data["file_list"] == "origin/filelist.f"
    assert workspace.design.input_filelist == origin / "filelist.f"
    for name in ["filelist.f", *sources]:
        assert (origin / name).read_bytes() == (project / "offline" / name).read_bytes()
    assert "set rtl_file [list " + " ".join(str(origin / s) for s in sources) + "]" in tcl


@pytest.mark.parametrize("sources", [["rtl/npc.v"], ["rtl/helper.v", "rtl/npc.v"]])
def test_refresh_preserves_plain_verilog_inputs(project, sources):
    (project / "rtl/helper.v").write_text("module helper; endmodule\n")
    _create(project, *sources)
    _, tcl = _refresh_and_reopen(project)
    origin = project / "default" / "origin"
    frozen = sources if len(sources) > 1 else ["npc.v"]
    assert "set rtl_file [list " + " ".join(str(origin / s) for s in frozen) + "]" in tcl


def test_refresh_expands_mixed_sources_and_preserves_include_directory(project):
    rtl = project / "rtl"
    (rtl / "include").mkdir()
    (rtl / "include/defs.svh").write_text("`define WIDTH 8\n")
    (rtl / "helper.sv").write_text('`include "defs.svh"\nmodule helper; endmodule\n')
    (rtl / "helper.f").write_text("+incdir+include\n+define+FAST\nhelper.sv\n")
    _create(project, "rtl/helper.f", "rtl/npc.v")
    workspace, tcl = _refresh_and_reopen(project)
    frozen = workspace.design.input_filelist
    assert frozen is not None and frozen.parent == project / "default/origin"
    assert parse_filelist(str(frozen)) == ["rtl/helper.sv", "rtl/npc.v"]
    assert frozen.read_text().splitlines()[:2] == ["+incdir+rtl/include", "+define+FAST"]
    assert (frozen.parent / "rtl/include/defs.svh").read_text() == "`define WIDTH 8\n"
    assert f"set filelist {frozen}" in tcl.splitlines()


def test_source_copy_failure_keeps_previous_workspace(project, monkeypatch):
    (project / "rtl/filelist.f").write_text("npc.v\n")
    _create(project, "rtl/filelist.f")
    original = shutil.copy2

    def fail_source_copy(src, dst, **kwargs):
        if Path(src) == project / "rtl/npc.v":
            raise OSError("source copy failed")
        return original(src, dst, **kwargs)

    monkeypatch.setattr(shutil, "copy2", fail_source_copy)
    (project / "rtl/npc.v").write_text("module npc(input clk, reset); endmodule\n")
    assert cli_main.run(["workspace", "refresh", "default", "--project", str(project)]) == 1
    assert (project / "default/origin/npc.v").read_text() == "module npc(input clk); endmodule\n"
