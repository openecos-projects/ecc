import os
from pathlib import Path

import pytest

from chipcompiler.data import create_workspace, get_pdk
from chipcompiler.data.parameter import Parameters


@pytest.fixture
def test_parameters():
    parameters = Parameters()
    parameters.data = {
        "design": "test",
        "top_module": "top",
        "clock": "clk",
        "frequency_max": 100,
    }
    return parameters


@pytest.fixture
def pdk(tmp_path, minimal_ics55_pdk_factory):
    return get_pdk(pdk_name="ics55", pdk_root=minimal_ics55_pdk_factory(tmp_path / "pdk"))


def _write_rtl_file(path, module_name):
    path.write_text(f"module {module_name}(); endmodule")


def _create_filelist(path, *entries):
    path.write_text("\n".join(entries) + "\n")


class TestCreateWorkspaceIntegration:
    def test_workspace_with_filelist(self, tmp_path, test_parameters, pdk):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        _write_rtl_file(project_dir / "gcd.v", "gcd")

        filelist = project_dir / "design.f"
        _create_filelist(filelist, "gcd.v")

        test_parameters.data["design"] = "gcd"
        test_parameters.data["top_module"] = "gcd"

        workspace_dir = tmp_path / "workspace"
        workspace = create_workspace(
            directory=str(workspace_dir),
            origin_def="",
            origin_verilog="",
            pdk=pdk,
            parameters=test_parameters,
            input_filelist=str(filelist),
        )
        assert workspace is not None

        assert os.path.exists(workspace_dir)
        assert os.path.exists(workspace_dir / "origin")
        assert os.path.exists(workspace_dir / "origin" / "design.f")
        assert os.path.exists(workspace_dir / "origin" / "gcd.v")
        assert (workspace_dir / "origin" / "gcd.v").read_text() == "module gcd(); endmodule"
        assert workspace.design.input_filelist == workspace_dir / "origin" / "design.f"
        assert isinstance(workspace.design.input_filelist, Path)

    def test_workspace_with_nested_filelist(self, tmp_path, test_parameters, pdk):
        project_dir = tmp_path / "project"
        (project_dir / "rtl" / "core").mkdir(parents=True)

        _write_rtl_file(project_dir / "rtl" / "core" / "alu.v", "alu")
        _write_rtl_file(project_dir / "rtl" / "core" / "ctrl.v", "ctrl")

        filelist = project_dir / "design.f"
        _create_filelist(filelist, "rtl/core/alu.v", "rtl/core/ctrl.v")

        workspace_dir = tmp_path / "workspace"
        create_workspace(
            directory=str(workspace_dir),
            origin_def="",
            origin_verilog="",
            pdk=pdk,
            parameters=test_parameters,
            input_filelist=str(filelist),
        )

        origin_dir = workspace_dir / "origin"
        assert (origin_dir / "rtl" / "core" / "alu.v").exists()
        assert (origin_dir / "rtl" / "core" / "ctrl.v").exists()

    def test_filelist_survives_workspace_reload(self, tmp_path, minimal_ics55_pdk_factory):
        from chipcompiler.data import load_workspace
        from chipcompiler.data.parameter import load_parameter, save_parameter
        from chipcompiler.data.workspace.config import workspace_config_path

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        _write_rtl_file(project_dir / "gcd.v", "gcd")

        filelist = project_dir / "design.f"
        _create_filelist(filelist, "gcd.v")

        pdk_root = minimal_ics55_pdk_factory(tmp_path / "ics55")
        workspace_dir = tmp_path / "workspace"
        create_workspace(
            directory=str(workspace_dir),
            origin_def="",
            origin_verilog="",
            pdk="ics55",
            parameters={
                "design": "gcd",
                "top_module": "gcd",
                "clock": "clk",
                "frequency_max": 100,
            },
            input_filelist=str(filelist),
            pdk_root=pdk_root,
        )

        frozen = workspace_dir / "origin" / "design.f"
        assert frozen.is_file()

        parameters = load_parameter(workspace_config_path(workspace_dir))
        assert parameters.data["file_list"] == "origin/design.f"

        reloaded = load_workspace(workspace_dir)
        assert reloaded.design.input_filelist == frozen

        parameters.data["file_list"] = str(frozen)
        assert save_parameter(parameters)
        assert load_workspace(workspace_dir).design.input_filelist == frozen

    def test_filelist_absolute_entries_rewritten_to_frozen_sources(self, tmp_path):
        from chipcompiler.data.workspace import copy_filelist_with_sources

        project_dir = tmp_path / "project"
        (project_dir / "rtl").mkdir(parents=True)
        (project_dir / "rtl" / "a.v").write_text("module a; endmodule\n")
        (project_dir / "rtl" / "b.v").write_text("module b; endmodule\n")
        filelist = project_dir / "design.f"
        filelist.write_text(
            f"{project_dir / 'rtl' / 'a.v'}\nrtl/b.v\n# a comment\n",
        )

        workspace_dir = tmp_path / "workspace"
        installed = copy_filelist_with_sources(str(filelist), str(workspace_dir))

        lines = (tmp_path / "workspace" / "origin" / "design.f").read_text().splitlines()
        assert lines[0] == "a.v"
        assert lines[1] == "rtl/b.v"
        assert lines[2] == "# a comment"
        assert (workspace_dir / "origin" / "a.v").exists()
        assert (workspace_dir / "origin" / "rtl" / "b.v").exists()
        assert installed == str(workspace_dir / "origin" / "design.f")

    def test_filelist_rewrite_handles_quoted_and_commented_entries(self, tmp_path):
        from chipcompiler.data.workspace import copy_filelist_with_sources

        project_dir = tmp_path / "project"
        (project_dir / "rtl").mkdir(parents=True)
        (project_dir / "rtl" / "a.v").write_text("module a; endmodule\n")
        filelist = project_dir / "design.f"
        filelist.write_text(f'"{project_dir / "rtl" / "a.v"}" # top\n')

        workspace_dir = tmp_path / "workspace"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        lines = (workspace_dir / "origin" / "design.f").read_text().splitlines()
        assert lines == ['"a.v" # top']
        assert (workspace_dir / "origin" / "a.v").exists()

    def test_filelist_absolute_duplicate_basenames_are_disambiguated(self, tmp_path):
        from chipcompiler.data.workspace import copy_filelist_with_sources

        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        (dir_a / "foo.v").write_text("module foo_a; endmodule\n")
        (dir_b / "foo.v").write_text("module foo_b; endmodule\n")
        filelist = tmp_path / "design.f"
        filelist.write_text(f"{dir_a / 'foo.v'}\n{dir_b / 'foo.v'}\n")

        workspace_dir = tmp_path / "workspace"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        lines = (workspace_dir / "origin" / "design.f").read_text().splitlines()
        assert lines[0] == "foo.v"
        assert lines[1] == "b_foo.v"
        assert (workspace_dir / "origin" / "foo.v").read_text() == "module foo_a; endmodule\n"
        assert (workspace_dir / "origin" / "b_foo.v").read_text() == "module foo_b; endmodule\n"

    def test_filelist_absolute_incdir_is_frozen_inside_origin(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources

        include_dir = tmp_path / "proj" / "include"
        include_dir.mkdir(parents=True)
        (include_dir / "defs.svh").write_text("`define FOO 1\n")
        (tmp_path / "proj" / "a.v").write_text("module a; endmodule\n")
        filelist = tmp_path / "design.f"
        filelist.write_text(f"+incdir+{include_dir}\n{tmp_path / 'proj' / 'a.v'}\n")

        workspace_dir = tmp_path / "workspace"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        lines = (workspace_dir / "origin" / "design.f").read_text().splitlines()
        assert lines[0] == "+incdir+include"
        assert (workspace_dir / "origin" / "include" / "defs.svh").exists()

    def test_load_workspace_rejects_symlinked_params_toml(self, tmp_path):
        from chipcompiler.data.workspace import load_workspace
        from chipcompiler.data.workspace.config import WorkspaceConfigError, save_workspace_config

        real_dir = tmp_path / "real-ws"
        save_workspace_config(str(real_dir), {"design": "gcd", "top_module": "gcd"}, None)
        workspace_dir = tmp_path / "linked-ws"
        (workspace_dir / "home").mkdir(parents=True)
        (workspace_dir / "home" / "flow.json").write_text('{"steps": []}')
        (workspace_dir / "home" / "params.toml").symlink_to(real_dir / "home" / "params.toml")

        import pytest

        with pytest.raises(WorkspaceConfigError):
            load_workspace(str(workspace_dir))

    def test_filelist_absolute_incdirs_with_same_basename_are_disambiguated(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources

        dir_a = tmp_path / "a" / "include"
        dir_b = tmp_path / "b" / "include"
        dir_a.mkdir(parents=True)
        dir_b.mkdir(parents=True)
        (dir_a / "defs.svh").write_text("`define A 1\n")
        (dir_b / "defs.svh").write_text("`define B 1\n")
        (tmp_path / "top.v").write_text("module top; endmodule\n")
        filelist = tmp_path / "design.f"
        filelist.write_text(f"+incdir+{dir_a}\n+incdir+{dir_b}\n{tmp_path / 'top.v'}\n")

        workspace_dir = tmp_path / "workspace"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        lines = (workspace_dir / "origin" / "design.f").read_text().splitlines()
        assert lines[0] == "+incdir+include"
        assert lines[1] == "+incdir+b_include"
        assert (workspace_dir / "origin" / "include" / "defs.svh").read_text() == "`define A 1\n"
        assert (workspace_dir / "origin" / "b_include" / "defs.svh").read_text() == "`define B 1\n"

    def test_filelist_parent_relative_entries_stay_contained_in_origin(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources

        proj_root = tmp_path / "proj"
        (proj_root / "main" / "rtl").mkdir(parents=True)
        (proj_root / "deps" / "a" / "include").mkdir(parents=True)
        (proj_root / "variants" / "default").mkdir(parents=True)

        (proj_root / "main" / "rtl" / "top.sv").write_text("module top; endmodule\n")
        (proj_root / "deps" / "a" / "include" / "pkg.svh").write_text("`define PKG 1\n")
        (proj_root / "variants" / "default" / "wrap.sv").write_text("module wrap; endmodule\n")

        filelist = proj_root / "variants" / "default" / "filelist.f"
        filelist.write_text(
            '+incdir+"../../deps/a/include" # dep headers\n'
            "../../main/rtl/top.sv # external source\n"
            "wrap.sv\n"
        )

        # Workspace inside its own directory must receive zero escaped main/ or deps/ trees.
        workspace_dir = proj_root / "ws"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        assert not (workspace_dir / "main").exists()
        assert not (workspace_dir / "deps").exists()
        assert not (proj_root / "ws" / "include").exists()
        origin = workspace_dir / "origin"
        assert (origin / "top.sv").read_text() == "module top; endmodule\n"
        assert (origin / "include" / "pkg.svh").read_text() == "`define PKG 1\n"
        assert (origin / "wrap.sv").read_text() == "module wrap; endmodule\n"
        assert (origin / "filelist.f").read_text().splitlines() == [
            '+incdir+"include" # dep headers',
            "top.sv # external source",
            "wrap.sv",
        ]

    def test_filelist_parent_relative_duplicate_basenames_are_disambiguated(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources

        for owner in ("a", "b"):
            (tmp_path / owner / "include").mkdir(parents=True)
            (tmp_path / owner / "include" / "defs.svh").write_text(f"`define {owner} 1\n")
            (tmp_path / owner / "mod.sv").write_text(f"module mod_{owner}; endmodule\n")

        variant_dir = tmp_path / "pkg" / "variants" / "def"
        variant_dir.mkdir(parents=True)
        (variant_dir / "local.sv").write_text("module local; endmodule\n")
        filelist = variant_dir / "design.f"
        filelist.write_text(
            "+incdir+../../../a/include\n"
            "+incdir+../../../b/include\n"
            "+incdir+../../../b/include\n"
            "../../../a/mod.sv\n"
            "../../../b/mod.sv\n"
            "local.sv\n"
        )

        workspace_dir = tmp_path / "ws"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        origin = workspace_dir / "origin"
        assert (origin / "include" / "defs.svh").read_text() == "`define a 1\n"
        assert (origin / "b_include" / "defs.svh").read_text() == "`define b 1\n"
        assert (origin / "mod.sv").read_text() == "module mod_a; endmodule\n"
        assert (origin / "b_mod.sv").read_text() == "module mod_b; endmodule\n"
        assert (origin / "design.f").read_text().splitlines() == [
            "+incdir+include",
            "+incdir+b_include",
            "+incdir+b_include",
            "mod.sv",
            "b_mod.sv",
            "local.sv",
        ]

    def test_filelist_external_entry_does_not_clobber_later_in_tree_entry(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources

        (tmp_path / "ext" / "include").mkdir(parents=True)
        (tmp_path / "ext" / "include" / "ext.svh").write_text("`define EXT 1\n")
        (tmp_path / "ext" / "a.v").write_text("module a_ext; endmodule\n")

        proj = tmp_path / "proj"
        (proj / "include").mkdir(parents=True)
        (proj / "include" / "in.svh").write_text("`define IN 1\n")
        (proj / "a.v").write_text("module a_in; endmodule\n")
        filelist = proj / "design.f"
        filelist.write_text("+incdir+../ext/include\n+incdir+include\n../ext/a.v\na.v\n")

        workspace_dir = tmp_path / "ws"
        copy_filelist_with_sources(str(filelist), str(workspace_dir))

        origin = workspace_dir / "origin"
        assert (origin / "ext_a.v").read_text() == "module a_ext; endmodule\n"
        assert (origin / "a.v").read_text() == "module a_in; endmodule\n"
        assert (origin / "ext_include" / "ext.svh").read_text() == "`define EXT 1\n"
        assert (origin / "include" / "in.svh").read_text() == "`define IN 1\n"
        assert (origin / "design.f").read_text().splitlines() == [
            "+incdir+ext_include",
            "+incdir+include",
            "ext_a.v",
            "a.v",
        ]

    def test_filelist_refuses_destination_escaping_origin_via_symlink(self, tmp_path):
        import pytest

        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources

        proj = tmp_path / "proj"
        (proj / "rtl").mkdir(parents=True)
        (proj / "rtl" / "a.v").write_text("module a; endmodule\n")
        filelist = proj / "design.f"
        filelist.write_text("rtl/a.v\n")

        outside = tmp_path / "outside"
        outside.mkdir()
        workspace_dir = tmp_path / "ws"
        (workspace_dir / "origin").mkdir(parents=True)
        (workspace_dir / "origin" / "rtl").symlink_to(outside, target_is_directory=True)

        with pytest.raises(ValueError, match="outside workspace origin"):
            copy_filelist_with_sources(str(filelist), str(workspace_dir))
        assert not (outside / "a.v").exists()

    def test_filelist_multi_path_symlink_and_dot_dot_incdirs_freeze_cleanly(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
        from chipcompiler.utility.filelist import parse_incdir_directives

        vendor_sub = tmp_path / "vendor" / "sub"
        vendor_hdr = tmp_path / "vendor" / "headers"
        vendor_sub.mkdir(parents=True)
        vendor_hdr.mkdir(parents=True)
        (vendor_hdr / "vendor.vh").write_text("`define VENDOR 1\n", encoding="utf-8")

        (tmp_path / "ext1").mkdir()
        (tmp_path / "ext2").mkdir()
        (tmp_path / "ext1" / "a.vh").write_text("`define A 1\n", encoding="utf-8")
        (tmp_path / "ext2" / "b.vh").write_text("`define B 2\n", encoding="utf-8")

        proj = tmp_path / "proj"
        (proj / "extra").mkdir(parents=True)
        (proj / "inc").mkdir()
        (proj / "headers").mkdir()
        (proj / "headers" / "decoy.vh").write_text("`define DECOY 1\n", encoding="utf-8")
        (proj / "inc" / "local.vh").write_text("`define LOCAL 1\n", encoding="utf-8")
        (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        (proj / "link").symlink_to(vendor_sub)
        filelist = proj / "design.f"
        filelist.write_text(
            "+incdir+../ext1+../ext2  # multi external\n"
            "+incdir+link/../headers\n"
            "+incdir+extra/../inc\n"
            "top.v\n",
            encoding="utf-8",
        )

        workspace_dir = tmp_path / "ws"
        frozen = copy_filelist_with_sources(str(filelist), str(workspace_dir))
        origin = workspace_dir / "origin"

        assert (origin / "ext1" / "a.vh").is_file()
        assert (origin / "ext2" / "b.vh").is_file()
        assert (origin / "headers" / "vendor.vh").is_file()
        assert not (origin / "headers" / "decoy.vh").exists()
        assert (origin / "inc" / "local.vh").is_file()
        assert not (origin / "extra").exists()
        assert parse_incdir_directives(frozen) == ["ext1", "ext2", "headers", "inc"]
        assert "+incdir+ext1+ext2  # multi external\n" in (origin / "design.f").read_text()
        assert "+incdir+inc\n" in (origin / "design.f").read_text()

    def test_filelist_preserves_in_tree_symlink_header_names_for_rtl_include(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
        from chipcompiler.utility.filelist import parse_filelist
        from chipcompiler.utility.rtl_inputs import rtl_input_files

        proj = tmp_path / "proj"
        (proj / "defs").mkdir(parents=True)
        (proj / "sub").mkdir()
        (proj / "real" / "sub").mkdir(parents=True)
        (proj / "defs" / "real.vh").write_text("`define WIDTH 8\n", encoding="utf-8")
        (proj / "alias.vh").symlink_to(proj / "defs" / "real.vh")
        (proj / "real" / "defs.vh").write_text("`define SIBLING 1\n", encoding="utf-8")
        (proj / "real" / "top.v").write_text(
            '`include "defs.vh"\nmodule sib; endmodule\n', encoding="utf-8"
        )
        (proj / "alias_dir").symlink_to(proj / "real", target_is_directory=True)
        (proj / "top.v").write_text(
            '`include "alias.vh"\nmodule top; endmodule\n', encoding="utf-8"
        )
        filelist = proj / "design.f"
        filelist.write_text(
            "top.v\nsub/../alias.vh\nalias_dir/top.v\nalias_dir/sub/../defs.vh\n",
            encoding="utf-8",
        )

        workspace_dir = tmp_path / "ws"
        frozen = copy_filelist_with_sources(str(filelist), str(workspace_dir))
        origin = workspace_dir / "origin"

        assert (origin / "alias.vh").read_text(encoding="utf-8") == "`define WIDTH 8\n"
        assert (origin / "alias_dir" / "defs.vh").read_text(encoding="utf-8") == (
            "`define SIBLING 1\n"
        )
        assert parse_filelist(frozen) == [
            "top.v",
            "alias.vh",
            "alias_dir/top.v",
            "alias_dir/defs.vh",
        ]
        assert rtl_input_files(str(origin / "top.v"), filelist=False) == [
            str((origin / "top.v").resolve()),
            str((origin / "alias.vh").resolve()),
        ]
        assert rtl_input_files(str(origin / "alias_dir" / "top.v"), filelist=False) == [
            str((origin / "alias_dir" / "top.v").resolve()),
            str((origin / "alias_dir" / "defs.vh").resolve()),
        ]

    def test_filelist_reserved_prefix_sources_round_trip(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
        from chipcompiler.utility.filelist import parse_filelist, validate_filelist

        vendor = tmp_path / "vendor"
        (vendor / "sub").mkdir(parents=True)
        for name in ("+alu.v", "-sub.v", "`clk.v", "top.v"):
            (vendor / name).write_text("module m; endmodule\n", encoding="utf-8")

        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "link").symlink_to(vendor / "sub")
        filelist = proj / "design.f"
        filelist.write_text(
            f"{vendor / '+alu.v'}\n{vendor / '-sub.v'}\n{vendor / '`clk.v'}\nlink/../top.v\n",
            encoding="utf-8",
        )

        workspace_dir = tmp_path / "ws"
        frozen = copy_filelist_with_sources(str(filelist), str(workspace_dir))
        assert parse_filelist(frozen) == ["./+alu.v", "./-sub.v", "./`clk.v", "top.v"]
        existing, missing = validate_filelist(frozen)
        assert existing == ["./+alu.v", "./-sub.v", "./`clk.v", "top.v"]
        assert missing == []

    def test_external_source_disambiguates_against_local_incdir_and_directory_names(self, tmp_path):
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
        from chipcompiler.utility.filelist import parse_filelist
        from chipcompiler.utility.rtl_inputs import rtl_input_files

        # External source sharing basename with a local `+incdir+.` header must not
        # clobber or substitute the local header in origin/.
        inc_proj = tmp_path / "inc_proj"
        vendor = tmp_path / "vendor"
        inc_proj.mkdir()
        vendor.mkdir()
        (inc_proj / "defs.vh").write_text("`define LOCAL 1\n", encoding="utf-8")
        (vendor / "defs.vh").write_text("`define VENDOR 1\n", encoding="utf-8")
        (inc_proj / "top.v").write_text(
            '`include "defs.vh"\nmodule top; endmodule\n', encoding="utf-8"
        )
        inc_fl = inc_proj / "design.f"
        inc_fl.write_text(f"+incdir+.\ntop.v\n{vendor / 'defs.vh'}\n", encoding="utf-8")
        inc_ws = tmp_path / "ws_inc_disambig"
        inc_frozen = copy_filelist_with_sources(str(inc_fl), str(inc_ws))
        assert (inc_ws / "origin" / "defs.vh").read_text(encoding="utf-8") == "`define LOCAL 1\n"
        assert (inc_ws / "origin" / "vendor_defs.vh").read_text(encoding="utf-8") == (
            "`define VENDOR 1\n"
        )
        assert parse_filelist(inc_frozen) == ["top.v", "vendor_defs.vh"]

        # External source named like an include dir disambiguates, symlinked subdirs
        # inside `+incdir+` are followed (with cycle guard), and spaced `+incdir+rtl + inc`
        # renders into a single token accepted by rtl_inputs.
        dir_proj = tmp_path / "dir_proj"
        (dir_proj / "rtl").mkdir(parents=True)
        (dir_proj / "inc").mkdir()
        vendor_inc = tmp_path / "vendor_inc"
        vendor_inc.mkdir()
        (vendor_inc / "vhdr.vh").write_text("`define VHDR 1\n", encoding="utf-8")
        (vendor_inc / "loop").symlink_to(dir_proj / "inc", target_is_directory=True)
        (dir_proj / "inc" / "vendor").symlink_to(vendor_inc, target_is_directory=True)
        (dir_proj / "rtl" / "defs.vh").write_text("`define RTL_HDR 1\n", encoding="utf-8")
        (vendor / "rtl").write_text("module vrtl; endmodule\n", encoding="utf-8")
        (dir_proj / "top.v").write_text(
            '`include "vendor/vhdr.vh"\n`include "defs.vh"\nmodule top; endmodule\n',
            encoding="utf-8",
        )
        dir_fl = dir_proj / "design.f"
        dir_fl.write_text(
            f"+incdir+rtl + inc\ntop.v\n{vendor / 'rtl'}\n",
            encoding="utf-8",
        )
        dir_ws = tmp_path / "ws_dir_cases"
        dir_frozen = copy_filelist_with_sources(str(dir_fl), str(dir_ws))
        assert (dir_ws / "origin" / "rtl" / "defs.vh").is_file()
        assert (dir_ws / "origin" / "vendor_rtl").is_file()
        assert (dir_ws / "origin" / "inc" / "vendor" / "vhdr.vh").is_file()
        assert "+incdir+rtl+inc\n" in Path(dir_frozen).read_text(encoding="utf-8")
        assert str((dir_ws / "origin" / "inc" / "vendor" / "vhdr.vh").resolve()) in rtl_input_files(
            dir_frozen, filelist=True
        )

    def test_freeze_rejects_escaping_filelist_symlink_and_unencodable_entries(self, tmp_path):
        import pytest

        from chipcompiler.data import OriginDesign, Workspace
        from chipcompiler.data.workspace.filelist_copy import copy_filelist_with_sources
        from chipcompiler.data.workspace.inputs import persist_origin_inputs

        # Symlink at origin/design.f pointing outside origin/ is refused before writing.
        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        fl = proj / "design.f"
        fl.write_text("top.v\n", encoding="utf-8")
        victim = tmp_path / "outside_victim.f"
        victim.write_text("KEEP ME\n", encoding="utf-8")
        esc_ws = tmp_path / "ws_escape_fl"
        (esc_ws / "origin").mkdir(parents=True)
        (esc_ws / "origin" / "design.f").symlink_to(victim)
        with pytest.raises(ValueError, match="outside workspace origin"):
            copy_filelist_with_sources(str(fl), str(esc_ws))
        assert victim.read_text(encoding="utf-8") == "KEEP ME\n"

        # Unencodable entries (including nonexistent `+incdir+o'h"are`) fail upfront
        # in persist_origin_inputs with zero files copied to origin/.
        bad_proj = tmp_path / "bad_proj"
        bad_proj.mkdir()
        (bad_proj / "good.v").write_text("module good; endmodule\n", encoding="utf-8")
        bad_fl = bad_proj / "design.f"
        bad_fl.write_text("good.v\n+incdir+o'h\"are\n", encoding="utf-8")
        bad_ws_dir = tmp_path / "ws_bad"
        bad_origin = bad_ws_dir / "origin"
        bad_origin.mkdir(parents=True)
        ws = Workspace(directory=bad_ws_dir, design=OriginDesign(name="bad", top_module="good"))
        with pytest.raises(ValueError, match="conflicting quotes"):
            persist_origin_inputs(
                ws,
                bad_origin,
                bad_ws_dir,
                origin_def=None,
                origin_verilog=None,
                input_filelist=bad_fl,
                golden_verilog=None,
            )
        assert list(bad_origin.iterdir()) == []
