import json
from pathlib import Path

import pytest

from chipcompiler.cli.project.rtl_import import RtlImportError, import_project_rtl


def _project(root: Path) -> None:
    (root / "rtl").mkdir(parents=True)
    (root / "ecc.toml").write_text(
        '[design]\nname = "demo"\ntop = "demo"\nrtl = ["rtl/demo.v"]\n',
        encoding="utf-8",
    )
    (root / "project.json").write_text(
        json.dumps({"schema_version": 1, "name": "demo", "base_design": {}, "workspaces": []}),
        encoding="utf-8",
    )


def test_import_filelist_preserves_layout_and_rewrites_paths(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "top").mkdir(parents=True)
    (source_root / "common").mkdir()
    (source_root / "top" / "demo.v").write_text("module demo; endmodule\n")
    (source_root / "common" / "defs.vh").write_text("`define DEMO 1\n")
    filelist = source_root / "sources.f"
    filelist.write_text("top/demo.v\ncommon/defs.vh\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert (project / "rtl/sources.f").read_text() == "top/demo.v\ncommon/defs.vh\n"
    assert (project / "rtl/top/demo.v").is_file()
    assert (project / "rtl/common/defs.vh").is_file()
    assert result["filelist"] == "rtl/sources.f"
    assert 'rtl = ["rtl/sources.f"]' in (project / "ecc.toml").read_text()
    manifest = json.loads((project / "project.json").read_text())
    assert manifest["base_design"]["rtl_list"] == ["rtl/top/demo.v", "rtl/common/defs.vh"]


def test_import_verilog_updates_project_inputs(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n")

    import_project_rtl(str(project), verilog=(str(source),))

    assert (project / "rtl/demo.v").is_file()
    assert 'rtl = ["rtl/demo.v"]' in (project / "ecc.toml").read_text()


def _files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def test_import_filelist_brings_its_include_directories_along(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "inc" / "bus").mkdir(parents=True)
    (source_root / "demo.v").write_text('`include "defs.vh"\nmodule demo; endmodule\n')
    (source_root / "inc" / "defs.vh").write_text("`define DEMO 1\n")
    (source_root / "inc" / "bus" / "axi.vh").write_text("`define AXI 1\n")
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+inc  // headers\ndemo.v\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == ["demo.v", "inc/bus/axi.vh", "inc/defs.vh", "sources.f"]
    # The directive already names the project-local directory: kept as written.
    assert (project / "rtl/sources.f").read_text() == "+incdir+inc  // headers\ndemo.v\n"
    assert result["include_dirs"] == ["rtl/inc"]
    # Headers are not sources.
    assert result["rtl"] == ["rtl/demo.v"]
    manifest = json.loads((project / "project.json").read_text())
    assert manifest["base_design"]["rtl_list"] == ["rtl/demo.v"]


def test_import_filelist_localizes_include_directories_outside_its_directory(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "top").mkdir(parents=True)
    (source_root / "shared").mkdir()
    vendor = tmp_path / "vendor" / "include"
    vendor.mkdir(parents=True)
    (source_root / "top" / "demo.v").write_text("module demo; endmodule\n")
    (source_root / "shared" / "defs.vh").write_text("`define DEMO 1\n")
    (vendor / "cells.vh").write_text("`define CELLS 1\n")
    filelist = source_root / "top" / "sources.f"
    filelist.write_text(f'+incdir+../shared\n+incdir+"{vendor}"  # vendor\ndemo.v\n')

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == [
        "demo.v",
        "include/cells.vh",
        "shared/defs.vh",
        "sources.f",
    ]
    assert (project / "rtl/sources.f").read_text() == (
        '+incdir+shared\n+incdir+"include"  # vendor\ndemo.v\n'
    )
    assert result["include_dirs"] == ["rtl/shared", "rtl/include"]


def test_import_filelist_copies_a_header_once_when_it_is_also_listed(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "common").mkdir(parents=True)
    (source_root / "demo.v").write_text("module demo; endmodule\n")
    (source_root / "common" / "defs.vh").write_text("`define DEMO 1\n")
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+common\n+incdir+./common\ndemo.v\ncommon/defs.vh\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == ["common/defs.vh", "demo.v", "sources.f"]
    assert result["include_dirs"] == ["rtl/common"]
    assert result["rtl"] == ["rtl/demo.v", "rtl/common/defs.vh"]


def test_import_filelist_with_its_own_directory_as_include_directory(tmp_path):
    # `+incdir+.` takes the whole source directory; a project created inside
    # it must not be copied into itself.
    source_root = tmp_path / "sources"
    project = source_root / "project"
    _project(project)
    (source_root / "demo.v").write_text("module demo; endmodule\n")
    (source_root / "defs.vh").write_text("`define DEMO 1\n")
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+.\ndemo.v\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == ["defs.vh", "demo.v", "sources.f"]
    assert (project / "rtl/sources.f").read_text() == "+incdir+.\ndemo.v\n"
    assert result["include_dirs"] == ["rtl"]


def test_import_filelist_rejects_a_missing_include_directory(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    source_root.mkdir()
    (source_root / "demo.v").write_text("module demo; endmodule\n")
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+missing\ndemo.v\n")
    config = (project / "ecc.toml").read_text()

    with pytest.raises(RtlImportError) as error:
        import_project_rtl(str(project), filelist=str(filelist))

    assert error.value.code == "rtl_incdir_not_found"
    assert error.value.path == str(source_root / "missing")
    # Nothing was imported.
    assert _files(project / "rtl") == []
    assert (project / "ecc.toml").read_text() == config


def test_import_filelist_disambiguates_colliding_include_directories(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    source_root.mkdir()
    (source_root / "demo.v").write_text("module demo; endmodule\n")
    for owner in ("a", "b"):
        (tmp_path / owner / "include").mkdir(parents=True)
        (tmp_path / owner / "include" / "defs.vh").write_text(f"`define OWNER_{owner} 1\n")
    filelist = source_root / "sources.f"
    filelist.write_text(f"+incdir+{tmp_path}/a/include\n+incdir+{tmp_path}/b/include\ndemo.v\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == [
        "b_include/defs.vh",
        "demo.v",
        "include/defs.vh",
        "sources.f",
    ]
    assert (project / "rtl/include/defs.vh").read_text() == "`define OWNER_a 1\n"
    assert (project / "rtl/b_include/defs.vh").read_text() == "`define OWNER_b 1\n"
    assert (project / "rtl/sources.f").read_text() == (
        "+incdir+include\n+incdir+b_include\ndemo.v\n"
    )
    assert result["include_dirs"] == ["rtl/include", "rtl/b_include"]


def test_import_filelist_disambiguates_colliding_external_sources(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    source_root.mkdir()
    for owner in ("ip_a", "ip_b"):
        (tmp_path / owner).mkdir(parents=True)
        (tmp_path / owner / "pkg.sv").write_text(f"package {owner}_pkg; endpackage\n")
    filelist = source_root / "sources.f"
    filelist.write_text(f"{tmp_path}/ip_a/pkg.sv\n{tmp_path}/ip_b/pkg.sv\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == ["ip_b_pkg.sv", "pkg.sv", "sources.f"]
    assert result["rtl"] == ["rtl/pkg.sv", "rtl/ip_b_pkg.sv"]
    assert (project / "rtl/sources.f").read_text() == "pkg.sv\nip_b_pkg.sv\n"


def test_import_filelist_disambiguates_external_source_named_like_source_subdir(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "sub").mkdir(parents=True)
    (source_root / "sub" / "top.v").write_text("module top; endmodule\n")
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (ext_dir / "sub").write_text("module ext_sub; endmodule\n")
    filelist = source_root / "sources.f"
    filelist.write_text(f"sub/top.v\n{ext_dir / 'sub'}\n")

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert _files(project / "rtl") == ["ext_sub", "sources.f", "sub/top.v"]
    assert result["rtl"] == ["rtl/sub/top.v", "rtl/ext_sub"]
    assert (project / "rtl/sources.f").read_text() == "sub/top.v\next_sub\n"


def test_import_verilog_reports_no_include_directories(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n")

    result = import_project_rtl(str(project), verilog=(str(source),))

    assert result["include_dirs"] is None


def _project_with_headers_to_import(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A project, a filelist with ``+incdir+inc`` and a directory outside the project."""
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "inc" / "nested").mkdir(parents=True)
    (source_root / "demo.v").write_text("module demo; endmodule\n")
    (source_root / "inc" / "nested" / "defs.vh").write_text("`define DEMO 1\n")
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+inc\ndemo.v\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    return project, filelist, outside


def test_import_filelist_keeps_include_files_inside_rtl_behind_a_directory_link(tmp_path):
    project, filelist, outside = _project_with_headers_to_import(tmp_path)
    (project / "rtl" / "inc").mkdir()
    (project / "rtl" / "inc" / "nested").symlink_to(outside, target_is_directory=True)

    with pytest.raises(RtlImportError) as error:
        import_project_rtl(str(project), filelist=str(filelist))

    assert error.value.code == "rtl_path_escape"
    assert list(outside.iterdir()) == []
    # Refused before anything is copied: the listed source is not there either.
    assert _files(project / "rtl") == []


def test_import_filelist_does_not_replace_a_file_outside_rtl_through_a_link(tmp_path):
    project, filelist, outside = _project_with_headers_to_import(tmp_path)
    victim = outside / "victim.vh"
    victim.write_text("keep me\n")
    (project / "rtl" / "inc" / "nested").mkdir(parents=True)
    (project / "rtl" / "inc" / "nested" / "defs.vh").symlink_to(victim)

    with pytest.raises(RtlImportError) as error:
        import_project_rtl(str(project), filelist=str(filelist), force=True)

    assert error.value.code == "rtl_path_escape"
    assert victim.read_text() == "keep me\n"


def test_import_filelist_follows_a_link_that_stays_inside_rtl(tmp_path):
    project, filelist, _outside = _project_with_headers_to_import(tmp_path)
    (project / "rtl" / "headers").mkdir()
    (project / "rtl" / "inc").mkdir()
    (project / "rtl" / "inc" / "nested").symlink_to(
        project / "rtl" / "headers", target_is_directory=True
    )

    import_project_rtl(str(project), filelist=str(filelist))

    assert (project / "rtl" / "headers" / "defs.vh").read_text() == "`define DEMO 1\n"


def test_import_filelist_does_not_copy_its_own_output_again(tmp_path):
    """The include directory is the project root: ``rtl/`` holds the previous import."""
    project = tmp_path / "project"
    _project(project)
    (project / "demo.v").write_text("module demo; endmodule\n")
    (project / "defs.vh").write_text("`define DEMO 1\n")
    filelist = project / "sources.f"
    filelist.write_text("+incdir+.\ndemo.v\n")

    for force in (False, True, True):
        import_project_rtl(str(project), filelist=str(filelist), force=force)

    imported = _files(project / "rtl")
    assert {"defs.vh", "demo.v"} <= set(imported)
    assert not (project / "rtl" / "rtl").exists()
    assert [name for name in imported if name.startswith("rtl/")] == []


def test_import_filelist_rejects_a_source_named_like_an_include_directory(tmp_path):
    """``rtl/inc`` cannot be both a copied file and the directory of the headers."""
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "inc").mkdir(parents=True)
    (source_root / "inc" / "defs.vh").write_text("`define DEMO 1\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "inc").write_text("module inc; endmodule\n")
    filelist = source_root / "sources.f"
    filelist.write_text(f"+incdir+inc\n{elsewhere / 'inc'}\n")

    with pytest.raises(RtlImportError) as error:
        import_project_rtl(str(project), filelist=str(filelist))

    assert error.value.code == "rtl_target_collision"
    # Refused before anything is copied.
    assert _files(project / "rtl") == []


def test_import_filelist_copies_headers_reached_through_a_directory_link(tmp_path):
    """``inc/alias -> real``: an include of ``alias/defs.vh`` still resolves after the import."""
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "inc" / "real").mkdir(parents=True)
    (source_root / "inc" / "real" / "defs.vh").write_text("`define DEMO 1\n")
    (source_root / "inc" / "alias").symlink_to("real", target_is_directory=True)
    # A link back to a parent directory must not send the walk in circles.
    (source_root / "inc" / "real" / "up").symlink_to(source_root / "inc", target_is_directory=True)
    (source_root / "demo.v").write_text('`include "alias/defs.vh"\nmodule demo; endmodule\n')
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+inc\ndemo.v\n")

    import_project_rtl(str(project), filelist=str(filelist))

    assert (project / "rtl" / "inc" / "alias" / "defs.vh").read_text() == "`define DEMO 1\n"
    assert (project / "rtl" / "inc" / "real" / "defs.vh").read_text() == "`define DEMO 1\n"
    assert not (project / "rtl" / "inc" / "real" / "up").exists()


def test_import_filelist_stops_at_directory_links_that_point_at_each_other(tmp_path):
    """``inc/a/to_b -> ../b`` and ``inc/b/to_a -> ../a``: the walk ends, the headers arrive."""
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    for name in ("a", "b"):
        (source_root / "inc" / name).mkdir(parents=True)
        (source_root / "inc" / name / f"{name}.vh").write_text(f"`define {name.upper()} 1\n")
    (source_root / "inc" / "a" / "to_b").symlink_to("../b", target_is_directory=True)
    (source_root / "inc" / "b" / "to_a").symlink_to("../a", target_is_directory=True)
    (source_root / "demo.v").write_text("module demo; endmodule\n")
    filelist = source_root / "sources.f"
    filelist.write_text("+incdir+inc\ndemo.v\n")

    import_project_rtl(str(project), filelist=str(filelist))

    imported = _files(project / "rtl")
    assert {"inc/a/a.vh", "inc/b/b.vh", "inc/a/to_b/b.vh", "inc/b/to_a/a.vh"} <= set(imported)
    assert max(name.count("/") for name in imported) <= 3


def test_public_rtl_import_rejects_inline_design_table_without_copying_files(
    tmp_path, capsys, plain_records
):
    from chipcompiler.cli import main as cli_main

    project = tmp_path / "project"
    _project(project)
    (project / "ecc.toml").write_text("design = { rtl = [] }\n", encoding="utf-8")
    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n", encoding="utf-8")

    rc = cli_main.run(
        [
            "rtl",
            "import",
            "--verilog",
            str(source),
            "--project",
            str(project),
            "--plain",
        ]
    )

    assert rc == 1
    records = plain_records(capsys.readouterr().out)
    assert records[0]["error"] == "config_error"
    assert _files(project / "rtl") == []
    assert (project / "ecc.toml").read_text(encoding="utf-8") == "design = { rtl = [] }\n"


def test_rtl_import_preserves_concurrent_config_edit_during_copy(tmp_path, monkeypatch):
    from contextlib import contextmanager

    import chipcompiler.cli.project.rtl_import as rtl_import_module

    project = tmp_path / "project"
    _project(project)
    source = tmp_path / "new.v"
    source.write_text("module new; endmodule\n", encoding="utf-8")
    toml_path = project / "ecc.toml"
    real_lock = rtl_import_module.manifest_lock
    calls = 0

    @contextmanager
    def spy_lock(root, *, blocking=True, dir_fd=None):
        nonlocal calls
        calls += 1
        # Simulate another process changing design.top after preflight while files were copying.
        with real_lock(root, blocking=blocking, dir_fd=dir_fd):
            if calls == 2:
                toml_path.write_text(
                    toml_path.read_text(encoding="utf-8").replace(
                        'top = "demo"', 'top = "renamed"'
                    ),
                    encoding="utf-8",
                )
            yield

    monkeypatch.setattr(rtl_import_module, "manifest_lock", spy_lock)

    import_project_rtl(str(project), verilog=(str(source),))

    assert calls == 2
    updated = toml_path.read_text(encoding="utf-8")
    assert 'top = "renamed"' in updated
    assert 'rtl = ["rtl/new.v"]' in updated


def test_public_rtl_import_translates_manifest_lock_errors(tmp_path, capsys, plain_records):
    from chipcompiler.cli import main as cli_main

    project = tmp_path / "project"
    _project(project)
    (project / ".manifest.lock").mkdir()
    source = tmp_path / "demo.v"
    source.write_text("module demo; endmodule\n", encoding="utf-8")

    rc = cli_main.run(
        [
            "rtl",
            "import",
            "--verilog",
            str(source),
            "--project",
            str(project),
            "--plain",
        ]
    )

    assert rc == 1
    records = plain_records(capsys.readouterr().out)
    assert records[0]["error"] == "manifest_lock_failed"
    assert _files(project / "rtl") == []


def test_rtl_import_second_lock_failure_and_manifest_failure_preserve_existing_bytes(
    tmp_path, monkeypatch, capsys, plain_records
):
    import stat
    from contextlib import contextmanager

    import chipcompiler.cli.project.rtl_import as rtl_import_module
    from chipcompiler.cli import main as cli_main

    project = tmp_path / "project"
    _project(project)
    toml_path = project / "ecc.toml"
    crlf_toml = b'[design]\r\nname = "demo"\r\ntop = "demo"\r\nrtl = ["rtl/demo.v"]\r\n'
    toml_path.write_bytes(crlf_toml)
    existing = project / "rtl" / "demo.v"
    existing.write_bytes(b"module old_demo; endmodule\n")
    existing.chmod(0o644)
    before_mode = stat.S_IMODE(existing.stat().st_mode)
    source = tmp_path / "demo.v"
    source.write_bytes(b"module new_demo; endmodule\n")
    source.chmod(0o444)
    real_lock = rtl_import_module.manifest_lock

    # Case 1: second lock acquisition fails during --force import; existing bytes and mode survive.
    calls = 0

    @contextmanager
    def fail_second_lock(root, *, blocking=True, dir_fd=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("lock unavailable on publish")
        with real_lock(root, blocking=blocking, dir_fd=dir_fd):
            yield

    monkeypatch.setattr(rtl_import_module, "manifest_lock", fail_second_lock)
    rc = cli_main.run(
        ["rtl", "import", "--verilog", str(source), "--force", "--project", str(project), "--plain"]
    )
    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "manifest_lock_failed"
    assert existing.read_bytes() == b"module old_demo; endmodule\n"
    assert stat.S_IMODE(existing.stat().st_mode) == before_mode
    assert toml_path.read_bytes() == crlf_toml

    # Case 2: manifest update fails after replacing with a read-only 0444 source;
    # replaced bytes, original mode, and CRLF ecc.toml bytes are all restored verbatim.
    monkeypatch.setattr(rtl_import_module, "manifest_lock", real_lock)
    monkeypatch.setattr(
        rtl_import_module, "update_manifest_locked", lambda _root, _mut, **_kw: False
    )
    rc = cli_main.run(
        ["rtl", "import", "--verilog", str(source), "--force", "--project", str(project), "--plain"]
    )
    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "manifest_update_failed"
    assert existing.read_bytes() == b"module old_demo; endmodule\n"
    assert stat.S_IMODE(existing.stat().st_mode) == before_mode
    assert toml_path.read_bytes() == crlf_toml


def test_rtl_import_filelist_preserves_source_mode_and_backup_rename_failure_cleans_temp(
    tmp_path, monkeypatch, capsys, plain_records
):
    import os
    import stat

    import chipcompiler.cli.project.rtl_import as rtl_import_module
    from chipcompiler.cli import main as cli_main

    # Case 1: --filelist preserves private 0600 mode on the rewritten filelist.
    project = tmp_path / "project_mode"
    _project(project)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    filelist = src_dir / "design.f"
    filelist.write_text("top.v\n", encoding="utf-8")
    filelist.chmod(0o600)

    rc = cli_main.run(["rtl", "import", "--filelist", str(filelist), "--project", str(project)])
    capsys.readouterr()
    assert rc == 0
    assert stat.S_IMODE((project / "rtl" / "design.f").stat().st_mode) == 0o600

    # Case 2: replacement keeps live dest intact until single os.replace, and failure
    # cleans up both staged temp and rollback backup siblings with zero leftover files.
    project2 = tmp_path / "project_replace_fail"
    _project(project2)
    existing = project2 / "rtl" / "demo.v"
    existing.write_bytes(b"module old_demo; endmodule\n")
    existing.chmod(0o600)
    before_inode = existing.stat().st_ino
    source = tmp_path / "demo.v"
    source.write_bytes(b"module new_demo; endmodule\n")
    real_replace = os.replace
    saw_live_dest = []

    def fail_install_replace(src, dst, *args, **kwargs):
        if Path(dst).name == existing.name:
            saw_live_dest.append((existing.exists(), existing.stat().st_ino, existing.read_bytes()))
            raise OSError("install replace failed")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(rtl_import_module.os, "replace", fail_install_replace)
    rc = cli_main.run(
        [
            "rtl",
            "import",
            "--verilog",
            str(source),
            "--force",
            "--project",
            str(project2),
            "--plain",
        ]
    )
    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "rtl_copy_failed"
    assert saw_live_dest == [(True, before_inode, b"module old_demo; endmodule\n")]
    assert existing.stat().st_ino == before_inode
    assert existing.read_bytes() == b"module old_demo; endmodule\n"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600
    assert sorted(p.name for p in (project2 / "rtl").iterdir()) == ["demo.v"]

    # Case 3: successful import inserting absent design.rtl preserves CRLF line endings.
    monkeypatch.setattr(rtl_import_module.os, "replace", real_replace)
    project3 = tmp_path / "project_crlf"
    _project(project3)
    toml_path = project3 / "ecc.toml"
    toml_path.write_bytes(b'[design]\r\nname = "demo"\r\ntop = "demo"\r\n')
    rc = cli_main.run(["rtl", "import", "--verilog", str(source), "--project", str(project3)])
    capsys.readouterr()
    assert rc == 0
    written = toml_path.read_bytes()
    assert b'rtl = ["rtl/demo.v"]\r\n' in written
    assert b"\n" not in written.replace(b"\r\n", b"")

    # Case 4: max-length 255-byte source basename imports and force-replaces without ENAMETOOLONG.
    project4 = tmp_path / "project_long_name"
    _project(project4)
    long_name = "a" * 253 + ".v"
    long_src = tmp_path / long_name
    long_src.write_bytes(b"module long_v1; endmodule\n")
    rc = cli_main.run(["rtl", "import", "--verilog", str(long_src), "--project", str(project4)])
    capsys.readouterr()
    assert rc == 0
    long_src.write_bytes(b"module long_v2; endmodule\n")
    rc = cli_main.run(
        ["rtl", "import", "--verilog", str(long_src), "--force", "--project", str(project4)]
    )
    capsys.readouterr()
    assert rc == 0
    assert (project4 / "rtl" / long_name).read_bytes() == b"module long_v2; endmodule\n"


def test_import_filelist_handles_multi_incdir_inline_comments_backticks_and_duplicates(tmp_path):
    from chipcompiler.utility.filelist import parse_filelist, parse_incdir_directives

    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "sub").mkdir(parents=True)
    (source_root / "extra").mkdir()
    (source_root / "inc").mkdir()
    (tmp_path / "ext1").mkdir()
    (tmp_path / "ext2").mkdir()
    (tmp_path / "ext_top").mkdir()
    (tmp_path / "ext1" / "a.vh").write_text("`define A 1\n", encoding="utf-8")
    (tmp_path / "ext2" / "b.vh").write_text("`define B 2\n", encoding="utf-8")
    (source_root / "inc" / "c.vh").write_text("`define C 3\n", encoding="utf-8")
    (source_root / "sub" / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
    (source_root / "mod#1.v").write_text("module mod1; endmodule\n", encoding="utf-8")
    # Symlinked source inside `+incdir+.` targeting same basename tests resolved-path dedup.
    ext_helper = tmp_path / "ext_top" / "helper.v"
    ext_helper.write_text("module helper; endmodule\n", encoding="utf-8")
    (source_root / "helper.v").symlink_to(ext_helper)
    filelist = source_root / "design.f"
    filelist.write_text(
        "`define SYNTHESIS 1\n"
        "+incdir+../ext1+../ext2  # external headers\n"
        "+incdir+extra/../inc\n"
        "+incdir+.\n"
        "sub/top.v  # primary entry\n"
        "./sub/top.v\n"
        '"mod#1.v"  # quoted hash\n'
        "helper.v\n",
        encoding="utf-8",
    )

    result = import_project_rtl(str(project), filelist=str(filelist))

    assert result["rtl"] == ["rtl/sub/top.v", "rtl/mod#1.v", "rtl/helper.v"]
    assert set(result["include_dirs"]) == {"rtl/ext1", "rtl/ext2", "rtl/inc", "rtl"}
    assert (project / "rtl" / "ext1" / "a.vh").is_file()
    assert (project / "rtl" / "ext2" / "b.vh").is_file()
    assert (project / "rtl" / "inc" / "c.vh").is_file()
    assert (project / "rtl" / "helper.v").read_text(encoding="utf-8") == (
        "module helper; endmodule\n"
    )
    imported_filelist = project / "rtl" / "design.f"
    rewritten = imported_filelist.read_text(encoding="utf-8")
    assert "`define SYNTHESIS 1\n" in rewritten
    assert "+incdir+ext1+ext2  # external headers\n" in rewritten
    assert "+incdir+inc\n" in rewritten
    assert "extra/../inc" not in rewritten
    assert "sub/top.v  # primary entry\n" in rewritten
    assert parse_filelist(str(imported_filelist)) == ["sub/top.v", "mod#1.v", "helper.v"]
    assert parse_incdir_directives(str(imported_filelist)) == ["ext1", "ext2", "inc", "."]


def test_import_filelist_rejects_self_referencing_filelist(tmp_path):
    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    source_root.mkdir()
    filelist = source_root / "design.f"
    filelist.write_text("design.f\n", encoding="utf-8")

    with pytest.raises(RtlImportError) as exc_info:
        import_project_rtl(str(project), filelist=str(filelist))

    assert exc_info.value.code == "rtl_target_collision"


def test_import_filelist_preserves_header_alias_and_rejects_unencodable_name(tmp_path):
    from chipcompiler.utility.filelist import parse_filelist
    from chipcompiler.utility.rtl_inputs import rtl_input_files

    project = tmp_path / "project"
    _project(project)
    source_root = tmp_path / "sources"
    (source_root / "defs").mkdir(parents=True)
    (tmp_path / "ext_a").mkdir()
    (tmp_path / "ext_b").mkdir()
    real_hdr = source_root / "defs" / "real.vh"
    real_hdr.write_text("`define IMPORT_OK 1\n", encoding="utf-8")
    (source_root / "alias.vh").symlink_to(real_hdr)
    (tmp_path / "ext_a" / "shared.vh").symlink_to(real_hdr)
    (tmp_path / "ext_b" / "shared.vh").symlink_to(real_hdr)
    (source_root / "top.v").write_text(
        '`include "alias.vh"\nmodule top; endmodule\n', encoding="utf-8"
    )
    filelist = source_root / "design.f"
    filelist.write_text(
        f"top.v\nalias.vh\n"
        f"{tmp_path / 'ext_a' / 'shared.vh'}\n{tmp_path / 'ext_b' / 'shared.vh'}\n",
        encoding="utf-8",
    )

    result = import_project_rtl(str(project), filelist=str(filelist))
    assert result["rtl"] == ["rtl/top.v", "rtl/alias.vh", "rtl/shared.vh"]
    assert parse_filelist(str(project / "rtl" / "design.f")) == [
        "top.v",
        "alias.vh",
        "shared.vh",
    ]
    assert rtl_input_files(str(project / "rtl" / "top.v"), filelist=False) == [
        str((project / "rtl" / "top.v").resolve()),
        str((project / "rtl" / "alias.vh").resolve()),
    ]

    bad_project = tmp_path / "bad_project"
    _project(bad_project)
    bad_root = tmp_path / "bad_sources"
    bad_root.mkdir()
    (bad_root / "o'h\"are.v").write_text("module bad; endmodule\n", encoding="utf-8")
    bad_fl = bad_root / "design.f"
    bad_fl.write_text("o'h\"are.v\n", encoding="utf-8")
    with pytest.raises(RtlImportError) as exc_info:
        import_project_rtl(str(bad_project), filelist=str(bad_fl))
    assert exc_info.value.code == "filelist_invalid"
    assert not (bad_project / "rtl" / "design.f").exists()
