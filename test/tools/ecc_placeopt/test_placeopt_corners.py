"""Tests for standalone C++20 ecc-placeopt integration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chipcompiler.data import StepEnum
from chipcompiler.tools.ecc_placeopt import (
    build_placeopt_argv,
    build_step,
    build_step_config,
    build_step_space,
    placeopt_cmd_manifest_path,
    placeopt_dp_config_path,
)

from ._helpers import _make_workspace


def test_hold_stage_margin_and_workspace_place_params(tmp_path):
    """Canonical hold_stage.hold_margin and place.* parameters propagate into placeopt."""
    ws = _make_workspace(
        tmp_path,
        sizer_cfg={"hold_stage": {"hold_margin": 0.12}},
    )
    ws.parameters.data = {"dreamplace": {"target_density": 0.65}}
    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")

    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    build_step_config(ws, step)
    manifest = json.loads(placeopt_cmd_manifest_path(step).read_text(encoding="utf-8"))
    argv = manifest["argv"]
    assert argv[argv.index("--hold-margin") + 1] == "0.12"
    dp_cfg = json.loads(placeopt_dp_config_path(step).read_text(encoding="utf-8"))
    assert dp_cfg["target_density"] == pytest.approx(0.65)


def test_pdk_override_macro_and_io_hold_libs_preserved(tmp_path):
    """Extra pdk.overrides.libs macros and ICS55 v2 FF IO libs are forwarded to ecc-placeopt."""
    ws = _make_workspace(tmp_path)
    lib_dir = tmp_path / "pdk" / "lib"
    std_tt = lib_dir / "ics55_tt_v1p2_25c_basic_nldm.lib"
    std_ff = lib_dir / "ics55_ff_v1p32_-40c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ff = lib_dir / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    sram_lib = lib_dir / "sram_4096x64.lib"
    for p in (std_tt, std_ff, io_tt, io_ff, sram_lib):
        p.write_text("library(x) {}\n", encoding="utf-8")

    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "rc_corner": "Cworst", "path": [str(std_tt)]},
                    {"corner": "MIN", "rc_corner": "Cbest", "path": [str(std_ff)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    ws.pdk.libs = [std_tt, io_tt, sram_lib]
    ws.pdk.config_variant = "ics55-v2"  # type: ignore[attr-defined]

    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    argv = build_placeopt_argv(ws, step)

    late_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--lib"]
    early_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--min-lib"]
    assert str(std_tt) in late_libs
    assert str(io_tt) in late_libs
    assert str(sram_lib) in late_libs
    assert str(std_ff) in early_libs
    assert str(io_ff) in early_libs
    assert str(sram_lib) in early_libs
    assert str(std_tt) not in early_libs
    assert str(io_tt) not in early_libs


def test_late_libs_prefer_max_corner_for_ics55_v2_and_match_ss_io(tmp_path):
    """Multi-corner ICS55 v2 selects MAX ss libs (plus matching ss IO & macros), not TYP tt."""
    ws = _make_workspace(
        tmp_path,
        sizer_cfg={
            "setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}},
            "hold_stage": {"global_routing_rc": {"corner": "MIN_m40/Cbest"}},
        },
    )
    lib_dir = tmp_path / "pdk" / "lib"
    std_ss = lib_dir / "ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
    std_tt = lib_dir / "ICsprout55_9TSVT_tt_v1p2_25c_basic_nldm.lib"
    std_ff = lib_dir / "ICsprout55_9TSVT_ff_v1p32_-40c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ss = lib_dir / "ics55_io_ss_v1p08_v2p97_125c_nldm.lib"
    io_ff = lib_dir / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    sram_ss = lib_dir / "sram_ss1p08v125c.lib"
    sram_tt = lib_dir / "sram_tt1p2v25c.lib"
    sram_ff = lib_dir / "sram_ff1p32vm40c.lib"
    pll_lib = lib_dir / "custom_pll.lib"
    for p in (std_ss, std_tt, std_ff, io_tt, io_ss, io_ff, sram_ss, sram_tt, sram_ff, pll_lib):
        p.write_text("library(x) {}\n", encoding="utf-8")

    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": [str(std_ss), str(sram_ss)]},
                    {"corner": "TYP", "path": [str(std_tt), str(sram_tt)]},
                    {"corner": "MIN", "path": [str(std_ff), str(sram_ff)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    # Even when pdk.overrides.libs carries TT stdcell + TT IO + extra PLL lib,
    # late libs must stay pure MAX (SS) without leaking TT stdcell/IO libs.
    ws.pdk.libs = [std_tt, io_tt, pll_lib]
    ws.pdk.config_variant = "ics55-v2"  # type: ignore[attr-defined]

    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, StepEnum.PLACEMENT.value, in_def, None)
    build_step_space(step)
    argv = build_placeopt_argv(ws, step)

    late_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--lib"]
    early_libs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--min-lib"]
    assert str(std_ss) in late_libs
    assert str(sram_ss) in late_libs
    assert str(io_ss) in late_libs
    assert str(pll_lib) in late_libs
    assert str(std_tt) not in late_libs
    assert str(io_tt) not in late_libs
    assert str(sram_tt) not in late_libs
    assert str(std_ff) in early_libs
    assert str(sram_ff) in early_libs
    assert str(io_ff) in early_libs
    assert str(pll_lib) in early_libs
    assert str(std_ss) not in early_libs
    assert str(std_tt) not in early_libs

    # Default ICS55 v2 workspaces (without pdk.overrides.libs) have SS libs in
    # workspace.pdk.libs; those MAX-corner libs must NEVER leak into --min-lib.
    ws.pdk.libs = [std_ss, pll_lib]
    argv_default_ss = build_placeopt_argv(ws, step)
    late_default_ss = [
        argv_default_ss[i + 1] for i, tok in enumerate(argv_default_ss) if tok == "--lib"
    ]
    early_default_ss = [
        argv_default_ss[i + 1] for i, tok in enumerate(argv_default_ss) if tok == "--min-lib"
    ]
    assert late_default_ss == [str(std_ss), str(sram_ss), str(pll_lib)]
    assert early_default_ss == [str(std_ff), str(sram_ff), str(pll_lib)]
    assert str(std_ss) not in early_default_ss

    # Single-corner PDK without MAX group cleanly falls back to TYP.
    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps({"liberty": [{"corner": "TYP", "path": [str(std_tt)]}]}),
        encoding="utf-8",
    )
    ws.pdk.libs = [std_tt, pll_lib]
    argv_single = build_placeopt_argv(ws, step)
    late_single = [argv_single[i + 1] for i, tok in enumerate(argv_single) if tok == "--lib"]
    assert late_single == [str(std_tt), str(pll_lib)]


def test_rcx_preroute_captab_auto_discovery_and_temperature_resolution(tmp_path):
    """Auto-discover OPEN_CAPTAB 1.0 pre-route CapTables and STA/RCX temperatures cleanly."""
    ws = _make_workspace(tmp_path, sizer_cfg={})
    tech_dir = tmp_path / "pdk" / "techfile"
    signoff_dir = tech_dir / "signoff"
    preroute_dir = tech_dir / "preRoute"
    signoff_dir.mkdir(parents=True)
    preroute_dir.mkdir(parents=True)

    # Signoff pattern tables lack pre-route markers; sibling preRoute/*.captab carry OPEN_CAPTAB.
    for corner_name in ("TYP", "RCbest", "RCworst", "Cbest", "Cworst"):
        (signoff_dir / f"demo_{corner_name}.captab").write_text(
            "SIGNOFF_2P5D_PATTERN_TABLE\n", encoding="utf-8"
        )
        (preroute_dir / f"demo_{corner_name}.captab").write_text(
            "# OpenCapTab 1.0\nFORMAT   OPEN_CAPTAB 1.0\nTEMP_C   25.0\n", encoding="utf-8"
        )

    rcx_json = tmp_path / "ws" / "config" / "rcx_ecc.json"
    rcx_json.write_text(
        json.dumps(
            {
                "corners": [
                    {
                        "name": "TYPICAL",
                        "temperature": [25],
                        "captab_file": str(signoff_dir / "demo_TYP.captab"),
                    },
                    {
                        "name": "RCbest",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_RCbest.captab"),
                    },
                    {
                        "name": "RCworst",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_RCworst.captab"),
                    },
                    {
                        "name": "Cbest",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_Cbest.captab"),
                    },
                    {
                        "name": "Cworst",
                        "temperature": [-40, 125],
                        "captab_file": str(signoff_dir / "demo_Cworst.captab"),
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    ws.config[StepEnum.RCX.value] = rcx_json
    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {
                        "corner": "MAX",
                        "temperature": 125,
                        "path": [str(tmp_path / "pdk" / "lib" / "std_typ.lib")],
                    },
                    {
                        "corner": "MIN",
                        "temperature": -40,
                        "path": [str(tmp_path / "pdk" / "lib" / "std_min.lib")],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    in_def = tmp_path / "in.def"
    in_def.write_text("VERSION 5.8 ;\nDESIGN demo_top ;\nEND DESIGN\n", encoding="utf-8")
    step = build_step(ws, StepEnum.ROUTING.value, in_def, None)
    build_step_space(step)
    argv = build_placeopt_argv(ws, step)

    assert argv[argv.index("--captbl") + 1] == str(preroute_dir / "demo_Cworst.captab")
    assert argv[argv.index("--early-res-captbl") + 1] == str(preroute_dir / "demo_Cbest.captab")
    assert "--early-captbl" not in argv
    assert argv[argv.index("--late-temp-c") + 1] == "125"
    assert argv[argv.index("--early-temp-c") + 1] == "-40"

    # Corner fallback (no Cworst/Cbest -> RCworst) and RCX temperature fallback when STA has none.
    rcx_json.write_text(
        json.dumps(
            {
                "corners": [
                    {
                        "name": "RCbest",
                        "temperature": [-20, 110],
                        "preroute_captab_file": str(preroute_dir / "demo_RCbest.captab"),
                    },
                    {
                        "name": "RCworst",
                        "temperature": [-20, 110],
                        "captab_file": str(preroute_dir / "demo_RCworst.captab"),
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    Path(ws.config[StepEnum.STA.value]).write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "path": [str(tmp_path / "pdk" / "lib" / "std_typ.lib")]}
                ]
            }
        ),
        encoding="utf-8",
    )
    argv_fb = build_placeopt_argv(ws, step)
    assert argv_fb[argv_fb.index("--captbl") + 1] == str(preroute_dir / "demo_RCworst.captab")
    assert argv_fb[argv_fb.index("--early-res-captbl") + 1] == str(
        preroute_dir / "demo_RCworst.captab"
    )
    assert argv_fb[argv_fb.index("--late-temp-c") + 1] == "110"
    assert argv_fb[argv_fb.index("--early-temp-c") + 1] == "-20"

    # Explicit sizer_ecc.json overrides always win over RCX auto-discovery.
    explicit_late = tmp_path / "pdk" / "rc" / "late.captbl"
    explicit_early = tmp_path / "pdk" / "rc" / "early.captbl"
    Path(ws.config["sizer"]).write_text(
        json.dumps(
            {
                "captbl": str(explicit_late),
                "early_captbl": str(explicit_early),
                "late_temp_c": 85,
                "early_temp_c": 0,
            }
        ),
        encoding="utf-8",
    )
    argv_ov = build_placeopt_argv(ws, step)
    assert argv_ov[argv_ov.index("--captbl") + 1] == str(explicit_late)
    assert argv_ov[argv_ov.index("--early-captbl") + 1] == str(explicit_early)
    assert "--early-res-captbl" not in argv_ov
    assert argv_ov[argv_ov.index("--late-temp-c") + 1] == "85"
    assert argv_ov[argv_ov.index("--early-temp-c") + 1] == "0"
