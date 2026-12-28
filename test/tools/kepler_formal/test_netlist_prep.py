"""Compare-copy preparation of LEC netlists: physical cells, empty ports, supply pins."""

import gzip
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from chipcompiler.tools.kepler_formal import netlist_prep
from chipcompiler.tools.kepler_formal.netlist_prep import (
    liberty_supply_pins,
    physical_cell_names,
    prepare_netlist,
)


@pytest.mark.parametrize(
    "data",
    [
        b"/* cell(BAD) { pg_pin(X) {} } */ cell(BUF) { /* } */ pg_pin(VDD) {} }",
        b"// cell(BAD) { pg_pin(X) {} }\ncell(BUF) { // }\n pg_pin(VDD) {} }",
        b"/* http://example\n */ cell(BUF) { pg_pin(VDD) {} } /* cell(BAD) { pg_pin(X) {} }",
        b"cell /* a */ (BUF) /* b */ { pg_pin /* c */ ( /* d */ VDD) /* e */ {} }",
        b"cell(BUF) // cell header\n { pg_pin // pin header\n (VDD) {} }",
        rb"""
        comment : "cell(BAD) { pg_pin(X) {} }";
        cell(BUF) {
            comment : "first line \
            /* not a comment // } \" pg_pin(X) {} {";
            comment : "ends in a backslash \\"; // pg_pin(Y) {}
            pg_pin(VDD) {}
        }
        """,
        rb"""
        cell(BUF) {
            comment : "first line \
            } cell(BAD) { pg_pin(X) {} \" {";
            pg_pin(VDD) {}
        }
        """,
    ],
    ids=["block", "line", "unterminated-block", "inline", "split-header", "escapes", "string"],
)
def test_liberty_comments_and_strings(data):
    assert netlist_prep._parse_liberty_supply_pins(data) == (("BUF", ("VDD",)),)


def test_liberty_only_collects_case_sensitive_groups_inside_closed_cells():
    data = b"""
    library(test) {
        pg_pin(OUTSIDE) {}
        test_cell(FAKE) { pg_pin(X) {} }
        cell_rise(RISE) { pg_pin(X) {} }
        Cell(WRONG_CASE) { pg_pin(X) {} }
        cell("Buf-A") {
            pin(Y) { timing() { cell_rise(table) { values("{}"); } } }
            test_cell() { pin(A) {} }
            related_pg_pin(X) {}
            PG_PIN(Y) {}
            pg_pin("VDD[0]") {}
        }
        cell(EMPTY) { pin(VDD) {} }
        cell(Buf-A) { pg_pin(vss) {} pg_pin(vss) {} }
        pg_pin(AFTER) {}
        cell(Buf-A) { pg_pin(TRUNCATED) {}
    """
    assert netlist_prep._parse_liberty_supply_pins(data) == (("Buf-A", ("VDD[0]", "vss")),)


def test_liberty_supply_pins_unions_files_and_follows_symlinks(tmp_path):
    first = tmp_path / "first.lib"
    first.write_text("cell(BUF) { pg_pin(VDD) {} }")
    second = tmp_path / "second.lib"
    second.write_text("cell(BUF) { pg_pin(VSS) {} } cell(INV) { pg_pin(VDD) {} }")
    link = tmp_path / "link.lib"
    link.symlink_to(first)
    empty = tmp_path / "empty.lib"
    empty.touch()
    loop = tmp_path / "loop.lib"
    loop.symlink_to(loop)

    paths = [tmp_path / "missing.lib", tmp_path, empty, loop, link, str(second)]
    assert liberty_supply_pins(paths) == {"BUF": {"VDD", "VSS"}, "INV": {"VDD"}}
    link.unlink()
    link.symlink_to(second)
    assert liberty_supply_pins([link]) == {"BUF": {"VSS"}, "INV": {"VDD"}}


@pytest.fixture
def lib(tmp_path):
    path = tmp_path / "test.lib"
    path.write_text("cell(BUF) { pg_pin(VDD) {} }")
    return path


def test_liberty_disk_cache_hit_after_clearing_memory(lib, cache_home, monkeypatch):
    expected = {"BUF": {"VDD"}}
    assert liberty_supply_pins([lib]) == expected
    (entry,) = (cache_home / "ecc" / "liberty_supply_pins").glob("*.json")
    assert json.loads(entry.read_text())["cells"] == {"BUF": ["VDD"]}

    netlist_prep._cached_file_supply_pins.cache_clear()
    monkeypatch.setattr(
        netlist_prep, "_parse_liberty_supply_pins", lambda _: pytest.fail("reparsed on disk hit")
    )
    assert liberty_supply_pins([lib]) == expected
    entry.unlink()
    assert liberty_supply_pins([lib]) == expected  # LRU hit without the disk entry.


@pytest.mark.parametrize("change", ["mtime", "size", "inode"])
def test_liberty_cache_tracks_file_changes(lib, tmp_path, change):
    assert liberty_supply_pins([lib]) == {"BUF": {"VDD"}}
    before = lib.stat()
    pin = "VSSIO" if change == "size" else "VSS"
    target = tmp_path / "replacement.lib" if change == "inode" else lib
    target.write_text(f"cell(BUF) {{ pg_pin({pin}) {{}} }}")
    mtime = before.st_mtime_ns + 1_000_000_000 if change == "mtime" else before.st_mtime_ns
    os.utime(target, ns=(before.st_atime_ns, mtime))
    if change == "inode":
        target.replace(lib)

    assert liberty_supply_pins([lib]) == {"BUF": {pin}}


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(None, id="broken-json"),
        *[
            pytest.param({field: -1}, id=field)
            for field in ("schema_version", "path", "dev", "ino", "size", "mtime_ns", "ctime_ns")
        ],
        pytest.param({"cells": []}, id="cells-not-dict"),
        pytest.param({"cells": {"BUF": "VDD"}}, id="pins-not-list"),
        pytest.param({"cells": {"BUF": [123]}}, id="pin-not-string"),
    ],
)
def test_liberty_disk_cache_rebuilds_invalid_entries(lib, cache_home, damage):
    expected = {"BUF": {"VDD"}}
    assert liberty_supply_pins([lib]) == expected
    (entry,) = (cache_home / "ecc" / "liberty_supply_pins").glob("*.json")
    original = json.loads(entry.read_text())
    entry.write_text("{broken" if damage is None else json.dumps(original | damage))

    netlist_prep._cached_file_supply_pins.cache_clear()
    assert liberty_supply_pins([lib]) == expected
    assert json.loads(entry.read_text()) == original


def test_liberty_cache_unwritable_directory_still_returns_pins(lib, cache_home):
    # A regular file blocks mkdir even when the tests run as root.
    (cache_home / "ecc").touch()
    assert liberty_supply_pins([lib]) == {"BUF": {"VDD"}}


def test_prepare_netlist_strips_physical_cells_and_decompresses(tmp_path):
    netlist = tmp_path / "lvs.v"
    netlist.write_text(
        "module gcd (clk);\n"
        "  input clk;\n"
        "  TAPX1_9TSVT BNDRY_CAP_1 (  );\n"
        "  FILL4_9TSVT FILL4_9TSVT_0 (  );\n"
        "  FILL4_9TSVT FILL4_9TSVT_1(.VDD(VDD));\n"
        "  FILLCAP16 DCAP_1 (  );\n"
        "  PFILL50 IOFIL_E_0 (  );\n"
        "  PCORNER corner_ll (  );\n"
        "endmodule\n"
    )
    physical = physical_cell_names(
        SimpleNamespace(
            fillers=["FILL4_9TSVT", "PFILL50"], tap_cell="TAPX1_9TSVT", end_cap="PCORNER"
        )
    )
    target = tmp_path / "gate_compare.v"

    prepared = prepare_netlist(netlist, target, physical)

    assert prepared == target
    text = target.read_text()
    assert "FILL" not in text
    assert "module gcd" in text

    # A netlist without physical cells is passed through untouched.
    clean = tmp_path / "syn.v"
    clean.write_text("module gcd (clk);\n  input clk;\nendmodule\n")
    assert prepare_netlist(clean, tmp_path / "unused.v", physical) == clean

    # gzip inputs are decompressed into the compare copy.
    gz = tmp_path / "syn.v.gz"
    gz.write_bytes(gzip.compress(b"module gcd (clk);\n  input clk;\nendmodule\n"))
    prepared_gz = prepare_netlist(gz, tmp_path / "golden_compare.v", physical)
    assert prepared_gz == tmp_path / "golden_compare.v"
    assert "module gcd" in prepared_gz.read_text()


def test_prepare_netlist_strips_empty_port_connections(tmp_path):
    netlist = tmp_path / "golden.v"
    netlist.write_text(
        "module top;\n"
        "  PAD_VDD pad0 (.VSS(),\n"
        "    .VDD1(vdd));\n"
        "  PAD_VSS pad1 (.VSS1(vss),\n"
        "    .VDDIO());\n"
        "  PAD_VDD pad2 (.VSSIO(), .VDD(vdd));\n"
        "endmodule\n"
    )
    target = tmp_path / "golden_compare.v"

    prepared = prepare_netlist(netlist, target, set())

    assert prepared == target
    text = prepared.read_text()
    assert ".VSS()" not in text
    assert ".VDDIO()" not in text
    assert ".VSSIO()" not in text
    assert "PAD_VDD pad0 (.VDD1(vdd));" in text
    assert "PAD_VSS pad1 (.VSS1(vss));" in text
    assert "PAD_VDD pad2 (.VDD(vdd));" in text


def test_prepare_netlist_skips_instance_scan_without_supply_nets(tmp_path):
    source = tmp_path / "gate.v"
    source.write_text("BUF u0 (.A(a), .VDD(VDDIO), .VSS(local_vss), .Y(y));\n")
    target = tmp_path / "gate_compare.v"

    with patch.object(netlist_prep, "_VERILOG_INSTANCE") as instances:
        prepared = prepare_netlist(source, target, set(), {"BUF": {"VDD", "VSS"}})

    instances.sub.assert_not_called()
    assert prepared == source
    assert not target.exists()


def test_strip_supply_connections_reuses_patterns_across_mixed_masters():
    supply_pins = {
        "BUF": {"VDD", "VSS"},
        "INV": {"VDD", "VSS"},
        "BIAS": {"VDD", "VSS", "VNW", "VPW"},
    }
    text = (
        "BUF u0 (.VDD(VDD), .A(a), .VNW(VDD), .Y(b));\n"
        "BIAS u1 (.A(b), .VDD(VDD), .VSS(VSS), .VNW( VDD ), .VPW(VSS), .Y(c));\n"
        "INV u2 (.A(c), .Y(d), .VSS(VSS));\n"
        "BIAS u3 (.VPW(VSS), .A(d), .VNW(bias), .Y(y));\n"
    )
    expected = (
        "BUF u0 (.A(a), .VNW(VDD), .Y(b));\n"
        "BIAS u1 (.A(b), .Y(c));\n"
        "INV u2 (.A(c), .Y(d));\n"
        "BIAS u3 (.A(d), .VNW(bias), .Y(y));\n"
    )

    with patch.object(
        netlist_prep, "_connection_patterns", wraps=netlist_prep._connection_patterns
    ) as compile_patterns:
        assert netlist_prep._strip_supply_connections(text, supply_pins) == (expected, 7)
    assert compile_patterns.call_count == 2


def test_prepare_netlist_strips_standard_cell_supply_connections(tmp_path):
    liberty = tmp_path / "stdcell.lib"
    liberty.write_text(
        "library(test) {\n"
        "  cell (BUFX24_9TLVT) {\n"
        "    pg_pin (VDD) { pg_type : primary_power; }\n"
        "    pg_pin (VSS) { pg_type : primary_ground; }\n"
        "  }\n"
        "}\n"
    )
    netlist = tmp_path / "gate.v"
    netlist.write_text(
        "module top;\n"
        "  BUFX24_9TLVT u0 (.A(a), .VDD(VDD), .VSS(VSS), .Y(y));\n"
        "  PVDD1 pad0 (.VDD1(PLL_AVDD));\n"
        "  PVDD2 pad1 (.VDD(PLL_DVDD));\n"
        "endmodule\n"
    )
    target = tmp_path / "gate_compare.v"

    prepared = prepare_netlist(netlist, target, set(), liberty_supply_pins([liberty]))

    assert prepared == target
    text = prepared.read_text()
    assert "BUFX24_9TLVT u0 (.A(a), .Y(y));" in text
    assert ".VDD1(PLL_AVDD)" in text
    assert ".VDD(PLL_DVDD)" in text


def test_prepare_netlist_strips_supply_connections_without_instance_whitespace(tmp_path):
    liberty = tmp_path / "stdcell.lib"
    liberty.write_text(
        "library(test) {\n"
        "  cell (BUFX24_9TLVT) {\n"
        "    pg_pin (VDD) { pg_type : primary_power; }\n"
        "    pg_pin (VSS) { pg_type : primary_ground; }\n"
        "  }\n"
        "}\n"
    )
    netlist = tmp_path / "gate.v"
    netlist.write_text(
        "module top;\n"
        "  BUFX24_9TLVT u0 (.A(a), .VDD(VDD), .VSS(VSS), .Y(y));\n"
        "  BUFX24_9TLVT u1(.A(a),.VDD(VDD),.VSS(VSS),.Y(y));\n"
        "  BUFX24_9TLVT \\u2 (.A(a), .VDD(VDD), .Y(y));\n"
        "endmodule\n"
    )
    target = tmp_path / "gate_compare.v"

    prepared = prepare_netlist(netlist, target, set(), liberty_supply_pins([liberty]))

    assert prepared == target
    text = prepared.read_text()
    assert "BUFX24_9TLVT u0 (.A(a), .Y(y));" in text
    assert "BUFX24_9TLVT u1(.A(a),.Y(y));" in text
    assert "BUFX24_9TLVT \\u2 (.A(a), .Y(y));" in text
    assert ".VDD(VDD)" not in text
    assert ".VSS(VSS)" not in text


def test_prepare_netlist_strips_final_supply_connection_from_spare_cell(tmp_path):
    liberty = tmp_path / "stdcell.lib"
    liberty.write_text(
        "library(test) {\n"
        "  cell (BUF) {\n"
        "    pg_pin (VDD) { pg_type : primary_power; }\n"
        "    pg_pin (VSS) { pg_type : primary_ground; }\n"
        "  }\n"
        "}\n"
    )
    netlist = tmp_path / "gate.v"
    netlist.write_text(
        "module top;\n"
        "  BUF spare (.A(), .Y(), .VDD(VDD), .VSS(VSS));\n"
        "  BUF compact(.A(),.Y(),.VDD(VDD),.VSS(VSS));\n"
        "endmodule\n"
    )
    target = tmp_path / "gate_compare.v"

    prepared = prepare_netlist(netlist, target, set(), liberty_supply_pins([liberty]))

    assert prepared == target
    text = prepared.read_text()
    assert "BUF spare ();" in text
    assert "BUF compact();" in text
    assert ".VDD(VDD)" not in text
    assert ".VSS(VSS)" not in text


def test_prepare_netlist_preserves_functional_supply_named_ports(tmp_path):
    netlist = tmp_path / "golden.v"
    netlist.write_text(
        "module leaf(input VDD, output Y); assign Y = VDD; endmodule\n"
        "module top(input VDD, output Y); leaf u0 (.VDD(VDD), .Y(Y)); endmodule\n"
    )
    target = tmp_path / "golden_compare.v"

    prepared = prepare_netlist(netlist, target, set(), {"BUFX24_9TLVT": {"VDD", "VSS"}})

    assert prepared == netlist
    assert ".VDD(VDD)" in netlist.read_text()


def test_prepare_netlist_filters_lef_physical_classes_without_name_assumptions(tmp_path):
    physical = {
        "PCORNER": "ENDCAP BOTTOMLEFT",
        "PFILL10": "PAD SPACER",
        "PFILL0001": "PAD SPACER",
        "well_contact": "CORE WELLTAP",
        "core_gap": "CORE SPACER",
        "edge_cap": "ENDCAP TOPRIGHT",
        "diode": "CORE ANTENNACELL",
    }
    functional = {
        "PCORNER_LOGIC": "CORE",
        "PFILL10_BUF": "CORE",
        "signal_pad": "PAD INPUT",
        "power_pad": "PAD POWER",
        "tie_high": "CORE TIEHIGH",
        "tie_low": "CORE TIELOW",
        "memory": "BLOCK",
        "pll": "BLOCK",
    }
    lef = tmp_path / "cells.lef"
    lef.write_text(
        "# MACRO commented_out CLASS CORE SPACER ; END commented_out\n"
        + "".join(
            f"MACRO {name}\n"
            f"  CLASS {cell_class} ;\n"
            '  PROPERTY note "CLASS CORE SPACER ;" ;\n'
            "  PIN VDD\n    USE POWER ;\n    PORT\n"
            "      CLASS CORE ;\n    END\n  END VDD\n"
            f"END {name}\n"
            for name, cell_class in (physical | functional).items()
        )
    )
    pdk = SimpleNamespace(lefs=[lef], fillers=[], tap_cell="", end_cap="")
    names = physical_cell_names(pdk)
    assert names == set(physical)

    retained = "".join(f"  {name} u_{name} (.A(a), .Y(y));\n" for name in functional)
    # Check multiple lines and an escaped instance name as well as empty cells.
    removed = "".join(f"  {name} u_{name} ();\n" for name in physical)
    original = (
        "module top(input a, output y);\n"
        + retained
        + removed
        + "  PFILL10 \\ring/fill[0] (\n    .VDD(VDD)\n  );\n"
        + "endmodule\n"
    )
    source = tmp_path / "routed.v"
    source.write_text(original)
    target = tmp_path / "gate_compare.v"

    assert prepare_netlist(source, target, names) == target
    assert [line for line in target.read_text().splitlines() if line.strip()] == (
        "module top(input a, output y);\n" + retained + "endmodule\n"
    ).splitlines()
    assert source.read_text() == original


def test_physical_cell_names_requires_configured_lef_to_exist(tmp_path):
    pdk = SimpleNamespace(lefs=[tmp_path / "missing.lef"])

    with pytest.raises(FileNotFoundError):
        physical_cell_names(pdk)


def test_physical_cell_names_strips_cover_and_pinless_pad_overlays_only(tmp_path):
    from chipcompiler.tools.kepler_formal.netlist_prep import pinless_overlay_names

    lef = tmp_path / "pads.lef"
    lef.write_text(
        "MACRO PAD_P50_DUP_LINE_B\n"
        "  CLASS PAD ;\n"
        "  OBS\n    LAYER MET4 ;\n      RECT 4.5 68.6 25.5 72.415 ;\n  END\n"
        "END PAD_P50_DUP_LINE_B\n"
        "MACRO PAD_50X69_STAGGER_B\n"
        "  CLASS COVER ;\n"
        "  OBS\n    LAYER MET4 ;\n      RECT 4.5 68.6 25.5 72.415 ;\n  END\n"
        "END PAD_50X69_STAGGER_B\n"
        "MACRO COVER_BUMP_ACTIVE\n"
        "  CLASS COVER BUMP ;\n"
        "  PIN SIG\n    DIRECTION INOUT ;\n  END SIG\n"
        "END COVER_BUMP_ACTIVE\n"
        "MACRO PAD_INPUT_ABSTRACT\n"
        "  CLASS PAD INPUT ;\n"
        "END PAD_INPUT_ABSTRACT\n"
        "MACRO PAD_POWER_ABSTRACT\n"
        "  CLASS PAD POWER ;\n"
        "END PAD_POWER_ABSTRACT\n"
        "MACRO PAD_X$\n"
        "  CLASS PAD ;\n"
        "END PAD_X$\n"
        "MACRO PAD_X[1]\n"
        "  CLASS COVER BUMP ;\n"
        "END PAD_X[1]\n"
        "MACRO PDBSDU\n"
        "  CLASS PAD ;\n"
        "  PIN PAD\n    DIRECTION INOUT ;\n    PORT\n"
        "      LAYER MET4 ;\n        RECT 4.5 68.6 25.5 72.415 ;\n    END\n  END PAD\n"
        "END PDBSDU"
    )
    pdk = SimpleNamespace(lefs=[lef], fillers=[], tap_cell="", end_cap="")
    names = physical_cell_names(pdk)
    assert names == {"PAD_P50_DUP_LINE_B", "PAD_50X69_STAGGER_B", "PAD_X$", "PAD_X[1]"}
    assert pinless_overlay_names(pdk) == names

    # Empty-port overlays are stripped while unexpectedly connected overlays stay intact.
    source = tmp_path / "gate.v"
    source.write_text(
        "module top(input in_sig);\n"
        "  PAD_P50_DUP_LINE_B IO_BOND_u0 ();\n"
        "  PAD_P50_DUP_LINE_B u_unexpected_conn (.SIG(in_sig));\n"
        "  COVER_BUMP_ACTIVE u_bump (.SIG(in_sig));\n"
        "endmodule\n"
    )
    target = tmp_path / "gate_compare.v"
    prepare_netlist(source, target, set(), empty_port_only_cells=pinless_overlay_names(pdk))
    out = target.read_text()
    assert "IO_BOND_u0" not in out
    assert "u_unexpected_conn (.SIG(in_sig))" in out
    assert "u_bump (.SIG(in_sig))" in out
