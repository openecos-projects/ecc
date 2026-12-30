"""Boundary cases that do not need a PDK installation or a Yosys process."""

import json

import pytest

import chipcompiler.tools.yosys.area.library as area_library
from chipcompiler.data.pdk import PDK
from chipcompiler.tools.yosys.area.library import Library, Master, inspect_geometry
from chipcompiler.tools.yosys.area.measure import measure
from chipcompiler.tools.yosys.area.memory import Limits, inventory
from chipcompiler.tools.yosys.area.runner import Mapping, _diagnose


def test_slang_unknown_module_before_yosys_error_summary():
    diagnostic = "top.sv:1:31: error: unknown module 'missing'"
    log = f"{diagnostic}\nERROR: Design elaboration failed; see full log for details\n"
    result = Mapping("top")

    _diagnose(result, log, code=1, last="")

    assert result == Mapping(
        "top",
        status="unresolved_blackbox",
        unresolved=[{"master": "missing", "category": "unknown_cell", "count": 1}],
        warnings=[diagnostic],
    )


@pytest.fixture
def library():
    return Library(
        {
            "NAND2X1_SVT": Master("comb", 1, 2, 2.1),
            "DFF": Master("ff", 2, 2, 4),
            "SDFF": Master("ff", 3, 2, 6),
            "LAT": Master("latch", 2, 2, 4),
            "RAM": Master("macro", 10, 20, 185),
            "ROM": Master("macro", 7, 8),
            "PAD": Master("io_pad", 20, 30),
            "FILL": Master("physical_only", 1, 2),
        },
        "NAND2X1_SVT",
        2.1,
        "",
        "",
    )


@pytest.mark.parametrize(
    ("depth", "limits", "stop"),
    [
        (256, Limits(8, 16, 16384), False),
        (256, Limits(7, 16, 16384), True),
        (256, Limits(8, 15, 16384), True),
        (256, Limits(8, 16, 16383), True),
        (2**31, Limits(32, 64, 50000), True),
    ],
)
def test_memory_limits_count_repeated_instances(library, depth, limits, stop):
    memory = {
        "type": "$mem",
        "parameters": {
            "WIDTH": "100000",
            "SIZE": depth,
            "RD_PORTS": "1",
            "WR_PORTS": "10",
            "INIT": "xx000",
            "CLK_ENABLE": "1",
            "RD_CLK_ENABLE": "0",
            "WR_CLK_ENABLE": "11",
        },
    }
    modules = {
        "top": {"cells": {"a": {"type": "bank"}, "b": {"type": "bank"}}},
        "bank": {"cells": {"mem": memory}},
        "unreachable": {"cells": {"extra": memory}},
    }
    memories, warnings, blocked = inventory(modules, "top", library, limits)
    assert blocked is stop
    bits = depth * 32
    assert memories == [
        {
            "module": "bank",
            "name": "mem",
            "type": "$mem",
            "count": 2,
            "width": 32,
            "size": depth,
            "bits": bits,
            "readPorts": 1,
            "writePorts": 2,
            "clkEnable": "1",
            "rdClkEnable": "0",
            "wrClkEnable": "11",
            "hasInit": True,
            "ffOnlyAreaLowerBoundUm2": {"min": 4 * bits, "max": 6 * bits},
        }
    ]
    assert warnings == ([] if depth == 256 else ["LARGE_INFERRED_MEMORY", "LARGE_AGGREGATE_MEMORY"])


def _measure(library, types):
    cells = {i: {"type": n, "connections": {}} for i, n in enumerate(types)}
    ports = {"y": {"direction": "output", "bits": [2]}}
    mapping = Mapping(
        "top",
        status="complete",
        ports=ports,
        modules={"top": {"cells": cells, "ports": ports, "netnames": ports}},
        stats={"design": {"area": 9876}, "modules": {"\\top": {"num_cells_by_type": types}}},
    )
    return measure(mapping, library, "", 100, assumed=True)


def test_disjoint_geometry_and_reconciliation(library):
    result = _measure(library, {"NAND2X1_SVT": 2, "RAM": 3, "ROM": 1, "PAD": 4, "FILL": 9})
    assert result["status"] == "complete"
    assert result["mappedStdCellAreaUm2"] == 4.2
    assert result["mappedStdCellCount"] == 2
    assert result["libertyLefReconciliationPct"] == 5
    assert result["macroInventory"][:2] == [
        {
            "master": "RAM",
            "category": "macro",
            "count": 3,
            "widthUm": 10,
            "heightUm": 20,
            "areaUm2": 200,
            "libertyAreaUm2": 185,
            "source": "lef_and_liberty",
        },
        {
            "master": "ROM",
            "category": "macro",
            "count": 1,
            "widthUm": 7,
            "heightUm": 8,
            "areaUm2": 56,
            "libertyAreaUm2": None,
            "source": "lef_only",
        },
    ]
    assert not result["clocks"]["confirmedClockless"]


@pytest.mark.parametrize(
    ("cell", "status"),
    [("LAT", "complete"), ("$alu", "partial"), ("missing", "unresolved_blackbox")],
)
def test_zero_ff_is_insufficient_clock_evidence(library, cell, status):
    result = _measure(library, {cell: 1})
    assert result["status"] == status
    assert not result["clocks"]["confirmedClockless"]


def test_inspect_geometry_resolves_inline_and_external_io_definitions(tmp_path, monkeypatch):
    tech = tmp_path / "tech.lef"
    tech.write_text(
        "LAYER M1 TYPE ROUTING ;\n"
        "LAYER M2 TYPE ROUTING ;\n"
        "LAYER M3 TYPE ROUTING ;\n"
        "LAYER M4 TYPE ROUTING ;\n"
    )
    configs = tmp_path / "ecc-configs" / "ecc"
    io_configs = configs / "io_cell"
    io_configs.mkdir(parents=True)
    (configs / "floorplan_ecc.json").write_text(
        json.dumps(
            {
                "phy_placer": {
                    "well_tap": {"cell_name": "TAP_CELL"},
                    "side_endcap": {
                        "left_cell_name": "ENDCAP_CELL",
                        "right_cell_name": "ENDCAP_CELL",
                    },
                    "boundary_tap": {"top_cell_name_list": ["BOUNDARY_CAP"]},
                }
            }
        )
    )
    (configs / "routing_ecc.json").write_text(
        json.dumps({"RT": {"-bottom_routing_layer": "M2", "-top_routing_layer": "M4"}})
    )
    (io_configs / "floorplan_ecc.json").write_text(
        json.dumps(
            {
                "die_builder": {
                    "margin": {
                        "left_micron": 140.0,
                        "right_micron": 140.0,
                        "top_micron": 140.0,
                        "bottom_micron": 140.0,
                    }
                },
                "io_placer": {
                    "io_cell": {
                        "definition": {
                            "corner": {"master": "INLINE_CORNER"},
                            "signal_masters": ["INLINE_SIG_PAD"],
                        }
                    }
                },
            }
        )
    )

    synthetic_library = Library(
        {
            "CORE_SITE": Master("site", 0.2, 1.8),
            "TAP_CELL": Master("physical_only", 1.0, 1.8),
            "ENDCAP_CELL": Master("physical_only", 0.8, 1.8),
            "BOUNDARY_CAP": Master("physical_only", 0.2, 1.8),
            "NAND2X1_SVT": Master("comb", 0.8, 1.8, 1.44),
            "INLINE_CORNER": Master("io_pad", 120.0, 120.0),
            "INLINE_SIG_PAD": Master("io_pad", 32.0, 120.0),
            "FILE_CORNER": Master("io_pad", 145.0, 145.0),
            "FILE_SIG_PAD": Master("io_pad", 36.0, 145.0),
        },
        "NAND2X1_SVT",
        1.44,
        "pdk_sha",
        "lib_sha",
    )
    monkeypatch.setattr(area_library, "read_library", lambda _: synthetic_library)
    pdk = PDK(name="external", root=tmp_path, tech=tech, site_core="CORE_SITE")

    expected = {
        "siteWidthUm": 0.2,
        "siteHeightUm": 1.8,
        "tapDistanceUm": 58.0,
        "tapCellWidthUm": 1.0,
        "sideEndcapWidthUm": 0.8,
        "boundaryCapHeightUm": 1.8,
        "macroPlacementHaloUm": 3.0,
        "macroRoutingHaloUm": 3.0,
        "macroDieMarginUm": 2.0,
        "ioDieMarginUm": 140.0,
        "cornerWidthUm": 120.0,
        "signalPadWidthUm": 32.0,
        "routingLayers": ["M2", "M3", "M4"],
        "nand2ReferenceMaster": "NAND2X1_SVT",
        "nand2ReferenceAreaUm2": 1.44,
        "pdkDigest": "pdk_sha",
        "libraryDigest": "lib_sha",
    }
    assert inspect_geometry(pdk) == expected

    # An explicit external definition_file_path overrides the inline definition.
    (io_configs / "custom_io.json").write_text(
        json.dumps({"corner": {"master": "FILE_CORNER"}, "signal_masters": ["FILE_SIG_PAD"]})
    )
    (io_configs / "floorplan_ecc.json").write_text(
        json.dumps(
            {
                "die_builder": {
                    "margin": {
                        "left_micron": 140.0,
                        "right_micron": 140.0,
                        "top_micron": 140.0,
                        "bottom_micron": 140.0,
                    }
                },
                "io_placer": {
                    "io_cell": {
                        "definition_file_path": "custom_io.json",
                        "definition": {
                            "corner": {"master": "INLINE_CORNER"},
                            "signal_masters": ["INLINE_SIG_PAD"],
                        },
                    }
                },
            }
        )
    )
    assert inspect_geometry(pdk) == {
        **expected,
        "cornerWidthUm": 145.0,
        "signalPadWidthUm": 36.0,
    }

    # A missing explicit definition_file_path does not silently fall back to inline definition.
    (io_configs / "custom_io.json").unlink()
    assert inspect_geometry(pdk) == {
        **expected,
        "cornerWidthUm": None,
        "signalPadWidthUm": None,
    }
