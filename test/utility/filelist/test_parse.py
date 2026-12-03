import os

import pytest

from chipcompiler.utility.filelist import (
    format_filelist_path,
    get_filelist_info,
    parse_filelist,
    resolve_path,
    resolve_real_path,
    rewrite_absolute_entries,
    rewrite_incdir_line,
    validate_filelist,
)


class TestParseFilelist:
    def test_parse_simple_filelist(self, tmp_path, create_filelist):
        filelist = tmp_path / "design.f"
        create_filelist(filelist, "rtl/gcd.v", "rtl/gcd_pkg.v")

        assert parse_filelist(str(filelist)) == ["rtl/gcd.v", "rtl/gcd_pkg.v"]

    def test_parse_with_comments(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text(
            "# This is a comment\nrtl/top.v\n// Another comment\nrtl/sub.v  # inline comment\n"
        )

        assert parse_filelist(str(filelist)) == ["rtl/top.v", "rtl/sub.v"]

    def test_parse_with_empty_lines(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text("rtl/file1.v\n\nrtl/file2.v\n\n\nrtl/file3.v\n")

        assert parse_filelist(str(filelist)) == ["rtl/file1.v", "rtl/file2.v", "rtl/file3.v"]

    def test_parse_with_quotes(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text("\"path with spaces/file.v\"\n'another path/file.v'\n")

        assert parse_filelist(str(filelist)) == ["path with spaces/file.v", "another path/file.v"]

    def test_skip_incdir_directives(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text("rtl/top.v\n+incdir+rtl/include\nrtl/sub.v\n")

        assert parse_filelist(str(filelist)) == ["rtl/top.v", "rtl/sub.v"]

    def test_error_on_y_directive(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text("rtl/top.v\n-y rtl/lib\nrtl/sub.v\n")

        with pytest.raises(ValueError, match="Unsupported filelist option.*-y"):
            parse_filelist(str(filelist))

    def test_error_on_v_directive(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text("rtl/top.v\n-v rtl/lib.v\nrtl/sub.v\n")

        with pytest.raises(ValueError, match="Unsupported filelist option.*-v"):
            parse_filelist(str(filelist))

    def test_error_on_f_directive(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text("rtl/top.v\n-f sub.f\nrtl/sub.v\n")

        with pytest.raises(ValueError, match="Unsupported filelist option.*-f"):
            parse_filelist(str(filelist))

    def test_skip_backtick_includes(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text('rtl/top.v\n`include "header.vh"\nrtl/sub.v\n')

        assert parse_filelist(str(filelist)) == ["rtl/top.v", "rtl/sub.v"]

    def test_nonexistent_filelist(self):
        with pytest.raises(FileNotFoundError):
            parse_filelist("/nonexistent/file.f")


class TestResolvePath:
    def test_resolve_relative_path(self, tmp_path):
        base_dir = str(tmp_path)
        expected = os.path.abspath(os.path.join(base_dir, "rtl/gcd.v"))
        assert resolve_path("rtl/gcd.v", base_dir) == expected

    def test_resolve_absolute_path(self, tmp_path):
        abs_path = "/absolute/path/file.v"
        assert resolve_path(abs_path, str(tmp_path)) == os.path.abspath(abs_path)

    def test_resolve_nested_path(self, tmp_path):
        base_dir = str(tmp_path)
        expected = os.path.abspath(os.path.join(base_dir, "rtl/core/alu.v"))
        assert resolve_path("rtl/core/alu.v", base_dir) == expected


class TestValidateFilelist:
    def test_validate_all_exist(self, tmp_path, write_rtl_file, create_filelist):
        rtl_dir = tmp_path / "rtl"
        rtl_dir.mkdir()
        write_rtl_file(rtl_dir / "gcd.v", "gcd")
        write_rtl_file(rtl_dir / "top.v", "top")

        filelist = tmp_path / "design.f"
        create_filelist(filelist, "rtl/gcd.v", "rtl/top.v")

        existing, missing = validate_filelist(str(filelist))
        assert existing == ["rtl/gcd.v", "rtl/top.v"]
        assert missing == []

    def test_validate_some_missing(self, tmp_path, write_rtl_file, create_filelist):
        rtl_dir = tmp_path / "rtl"
        rtl_dir.mkdir()
        write_rtl_file(rtl_dir / "gcd.v", "gcd")

        filelist = tmp_path / "design.f"
        create_filelist(filelist, "rtl/gcd.v", "rtl/missing.v")

        existing, missing = validate_filelist(str(filelist))
        assert existing == ["rtl/gcd.v"]
        assert missing == ["rtl/missing.v"]

    def test_validate_all_missing(self, tmp_path, create_filelist):
        filelist = tmp_path / "design.f"
        create_filelist(filelist, "rtl/missing1.v", "rtl/missing2.v")

        existing, missing = validate_filelist(str(filelist))
        assert existing == []
        assert missing == ["rtl/missing1.v", "rtl/missing2.v"]


class TestGetFilelistInfo:
    def test_get_info(self, tmp_path, write_rtl_file, create_filelist):
        rtl_dir = tmp_path / "rtl"
        rtl_dir.mkdir()
        write_rtl_file(rtl_dir / "gcd.v", "gcd")

        filelist = tmp_path / "design.f"
        create_filelist(filelist, "rtl/gcd.v", "rtl/missing.v")

        info = get_filelist_info(str(filelist))

        assert info["filelist"] == os.path.abspath(str(filelist))
        assert info["base_dir"] == str(tmp_path)
        assert info["total_files"] == 2
        assert info["existing_files"] == ["rtl/gcd.v"]
        assert info["missing_files"] == ["rtl/missing.v"]
        assert "rtl/gcd.v" in info["file_sizes"]
        assert info["file_sizes"]["rtl/gcd.v"] > 0


class TestParseIncdirDirectives:
    def test_parse_single_incdir(self, parse_incdir_from_content):
        dirs = parse_incdir_from_content("+incdir+./include\nrtl/top.v\n")
        assert dirs == ["./include"]

    def test_parse_multiple_incdir(self, parse_incdir_from_content):
        content = "+incdir+./include\n+incdir+./rtl/common\n+incdir+../shared/headers\nrtl/top.v\n"
        dirs = parse_incdir_from_content(content)
        assert dirs == ["./include", "./rtl/common", "../shared/headers"]

    def test_parse_incdir_current_dir(self, parse_incdir_from_content):
        dirs = parse_incdir_from_content("+incdir+./\nrtl/top.v\n")
        assert dirs == ["./"]

    def test_parse_incdir_with_comments(self, parse_incdir_from_content):
        content = (
            "+incdir+./include  # Main headers\n+incdir+./rtl/common // Common headers\nrtl/top.v\n"
        )
        dirs = parse_incdir_from_content(content)
        assert dirs == ["./include", "./rtl/common"]

    def test_parse_incdir_with_quotes(self, parse_incdir_from_content):
        dirs = parse_incdir_from_content('+incdir+"./include"\nrtl/top.v\n')
        assert dirs == ["./include"]

    def test_parse_incdir_empty_filelist(self, parse_incdir_from_content):
        dirs = parse_incdir_from_content("rtl/top.v\nrtl/sub.v\n")
        assert dirs == []

    def test_parse_incdir_skip_comments(self, parse_incdir_from_content):
        content = "# +incdir+./should_skip\n// +incdir+./also_skip\n+incdir+./valid\n"
        dirs = parse_incdir_from_content(content)
        assert dirs == ["./valid"]

    def test_parse_incdir_with_spaces(self, parse_incdir_from_content):
        content = (
            "+incdir+ ./include\n"
            "+incdir+  ./rtl/common  \n"
            '+incdir+ "./quoted"  # comment\n'
            "  +incdir+./leading\n"
            "\t+incdir+./tab\n"
        )
        dirs = parse_incdir_from_content(content)
        assert dirs == ["./include", "./rtl/common", "./quoted", "./leading", "./tab"]

    def test_parse_incdir_multiple_paths_in_single_directive(self, parse_incdir_from_content):
        content = (
            "+incdir+./inc1+./inc2+  # trailing plus and comment\n"
            '+incdir+"./dir+plus"+"./dir with spaces" // quoted plus\n'
            "+incdir+\"./inc#hash\"+'./inc//slash'+o'hare/inc  # quoted comment chars\n"
        )
        assert parse_incdir_from_content(content) == [
            "./inc1",
            "./inc2",
            "./dir+plus",
            "./dir with spaces",
            "./inc#hash",
            "./inc//slash",
            "o'hare/inc",
        ]

    def test_quoted_comment_markers_and_unquoted_apostrophes(self, tmp_path):
        filelist = tmp_path / "design.f"
        filelist.write_text(
            '"rtl/a#b.v"  # trailing comment\n'
            "'rtl/c//d.v' // trailing slash comment\n"
            "rtl/o'hare.v  # apostrophe in unquoted filename\n",
            encoding="utf-8",
        )
        assert parse_filelist(str(filelist)) == ["rtl/a#b.v", "rtl/c//d.v", "rtl/o'hare.v"]
        assert format_filelist_path("rtl/a#b.v") == '"rtl/a#b.v"'
        assert format_filelist_path("rtl/o'hare.v") == '"rtl/o\'hare.v"'
        assert format_filelist_path("a+b", for_incdir=True) == '"a+b"'
        assert format_filelist_path("+alu.v") == "./+alu.v"
        assert format_filelist_path("-sub.v") == "./-sub.v"
        assert format_filelist_path("`clk.v") == "./`clk.v"
        assert format_filelist_path("#hdr.v") == '"./#hdr.v"'
        with pytest.raises(ValueError, match="conflicting quotes"):
            format_filelist_path("o'h\"#one.v")
        with pytest.raises(ValueError, match="line breaks"):
            format_filelist_path("bad\nname.v")
        with pytest.raises(ValueError, match="line breaks"):
            format_filelist_path("rtl/a\u2028b.v")
        with pytest.raises(ValueError, match="line breaks"):
            format_filelist_path("rtl/a\x85b.v")

    def test_resolve_real_path_and_validate_filelist_follow_symlinks_before_dot_dot(self, tmp_path):
        vendor_sub = tmp_path / "vendor" / "sub"
        vendor_hdr = tmp_path / "vendor" / "headers"
        vendor_sub.mkdir(parents=True)
        vendor_hdr.mkdir(parents=True)
        vendor_top = tmp_path / "vendor" / "top.v"
        vendor_top.write_text("module top; endmodule\n", encoding="utf-8")
        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "link").symlink_to(vendor_sub)
        assert resolve_real_path("link/../headers", str(proj)) == str(vendor_hdr.resolve())

        filelist = proj / "design.f"
        filelist.write_text("link/../top.v\n", encoding="utf-8")
        existing, missing = validate_filelist(str(filelist))
        assert existing == ["link/../top.v"]
        assert missing == []
        info = get_filelist_info(str(filelist))
        assert info["file_sizes"]["link/../top.v"] == vendor_top.stat().st_size

        # Symlinked `link/..` in the filelist's own path also resolves with OS semantics.
        real_dir = tmp_path / "real_root" / "sub"
        real_proj = tmp_path / "real_root" / "design_dir"
        real_dir.mkdir(parents=True)
        real_proj.mkdir(parents=True)
        (real_proj / "gcd.v").write_text("module gcd; endmodule\n", encoding="utf-8")
        (real_proj / "filelist.f").write_text("gcd.v\n", encoding="utf-8")
        via_link = tmp_path / "via_link"
        via_link.symlink_to(real_dir)
        aliased_filelist = str(via_link / ".." / "design_dir" / "filelist.f")
        assert validate_filelist(aliased_filelist) == (["gcd.v"], [])
        assert get_filelist_info(aliased_filelist)["missing_files"] == []


class TestRewriteIncdirLine:
    def test_rewrites_multiple_entries_preserving_comments_quotes_and_crlf(self):
        mapping = {"../ext1": "ext1", "../ext2": "ext 2"}
        line = "  +incdir+../ext1+./local+../ext2  # headers\r\n"
        assert (
            rewrite_incdir_line(line, mapping.get)
            == '  +incdir+ext1+./local+"ext 2"  # headers\r\n'
        )
        assert rewrite_incdir_line("+incdir+./local  # keep\n", mapping.get) == (
            "+incdir+./local  # keep\n"
        )
        assert rewrite_incdir_line("+incdir+first + second  # spaced\n", lambda _: None) == (
            "+incdir+first+second  # spaced\n"
        )
        assert (
            rewrite_incdir_line('+incdir+"a b" + "c d"  # quoted\n', lambda _: None)
            == '+incdir+"a b"+"c d"  # quoted\n'
        )
        # Standalone CR and Unicode line endings are preserved so the next source stays separate.
        assert rewrite_incdir_line("+incdir+../ext1\r", {"../ext1": "ext1"}.get) == (
            "+incdir+ext1\r"
        )
        assert rewrite_incdir_line("+incdir+../ext1\u2028", {"../ext1": "ext1"}.get) == (
            "+incdir+ext1\u2028"
        )


class TestRewriteAbsoluteEntries:
    def test_rewrites_absolute_entries_to_basenames(self):
        content = "/abs/path/gcd.sv\n/abs/path/+alu.v\n/abs/path/-sub.v\nrtl/relative.sv\n"

        assert rewrite_absolute_entries(content) == (
            "gcd.sv\n./+alu.v\n./-sub.v\nrtl/relative.sv\n"
        )

    def test_keeps_quotes_and_comments(self):
        content = '"/abs/path with spaces/gcd.sv"  # top\n// comment\n+incdir+./include\n'

        assert rewrite_absolute_entries(content) == (
            '"gcd.sv"  # top\n// comment\n+incdir+./include\n'
        )

    def test_relative_only_content_is_unchanged(self):
        content = "rtl/gcd.sv\ngcd_pkg.sv"

        assert rewrite_absolute_entries(content) == content

    def test_rejects_unsupported_options(self):
        with pytest.raises(ValueError, match="Unsupported filelist option"):
            rewrite_absolute_entries("-f nested.f\n")
