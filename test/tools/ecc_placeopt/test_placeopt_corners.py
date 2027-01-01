"""Tests for certified PlaceOpt CLI flags, multi-corner Liberty/IO matching, and OPEN_CAPTAB."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.timing_constraints import generate_timing_scripts
from chipcompiler.runtime.protocol.termination import active_attempt_id
from chipcompiler.runtime.spi.tool import active_managed_runner
from chipcompiler.tools.ecc_placeopt import adapter
from chipcompiler.tools.ecc_placeopt.liberty import select_secondary_setup_libs
from chipcompiler.tools.ecc_placeopt.modes import build_invocation_plan
from chipcompiler.tools.ecc_placeopt.scenarios import ScenarioInputs, build_scenario_inputs
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities, probe_capabilities


def _options(plan, name: str) -> list[str]:
    return [
        value for flag, value in zip(plan.argv[1::2], plan.argv[2::2], strict=True) if flag == name
    ]


def _opensta_caps() -> PlaceOptCapabilities:
    return PlaceOptCapabilities(
        version="0.1.0",
        sta_backends=("opensta", "ista_inc"),
        opensta_linked=True,
        supports_clock_policy=True,
        supports_progress_jsonl=True,
    )


def _ista_caps() -> PlaceOptCapabilities:
    return replace(_opensta_caps(), sta_backends=("ista_inc",), opensta_linked=False)


def test_certified_three_stage_cli_defaults_and_opensta_phase2_gating(workspace, make_step):
    """3-stage flow emits certified Phase-2/HFN/ConeOpt/RT flags and resident DR by default."""
    opt = {"max_fanout": 32, "max_utilization": 0.96}

    def plan(stage, config, caps):
        return build_invocation_plan(
            workspace,
            make_step(stage),
            binary="ecc-placeopt",
            placement_config={"target_density": 0.6},
            optimization_config=config,
            scenarios=ScenarioInputs(),
            capabilities=caps,
        )

    # 1. placement with OpenSTA emits Phase-2 physyn, 2-tier HFN, ConeOpt, and --rt-config.
    pl_opensta = plan("placement", opt, _opensta_caps())
    assert _options(pl_opensta, "--mode") == ["place_opt_unified"]
    assert _options(pl_opensta, "--rt-config") == [str(workspace.config["routing"])]
    assert _options(pl_opensta, "--phase2-engine") == ["physyn"]
    assert _options(pl_opensta, "--phase2-max-cones") == ["10"]
    assert _options(pl_opensta, "--enable-two-tier-hfn") == ["1"]
    assert _options(pl_opensta, "--cone-opt-windows") == ["2"]
    assert _options(pl_opensta, "--cone-opt-area-budget") == ["0.03"]
    assert _options(pl_opensta, "--max-fanout") == ["32"]
    assert _options(pl_opensta, "--max-utilization") == ["0.96"]
    assert "--dr-mode" not in pl_opensta.argv
    assert pl_opensta.effective_params["phase2_engine"] == "physyn"
    assert pl_opensta.effective_params["phase2_max_cones"] == 10
    assert pl_opensta.effective_params["enable_two_tier_hfn"] is True
    assert pl_opensta.effective_params["cone_opt_windows"] == 2
    assert pl_opensta.effective_params["cone_opt_area_budget"] == pytest.approx(0.03)
    assert pl_opensta.effective_params["max_fanout"] == 32
    assert pl_opensta.effective_params["max_utilization"] == pytest.approx(0.96)

    # 2. placement with ista_inc omits --phase2-engine/--phase2-max-cones (OpenSTA-only in C++).
    pl_ista = plan("placement", opt, _ista_caps())
    assert "--phase2-engine" not in pl_ista.argv
    assert "--phase2-max-cones" not in pl_ista.argv
    assert _options(pl_ista, "--enable-two-tier-hfn") == ["1"]
    assert _options(pl_ista, "--cone-opt-windows") == ["2"]
    assert _options(pl_ista, "--cone-opt-area-budget") == ["0.03"]
    assert _options(pl_ista, "--rt-config") == [str(workspace.config["routing"])]

    # 3. placement with phase2_engine="legacy" omits --phase2-engine even on OpenSTA.
    pl_legacy = plan("placement", {"placeopt": {"phase2_engine": "legacy"}}, _opensta_caps())
    assert "--phase2-engine" not in pl_legacy.argv
    assert "--phase2-max-cones" not in pl_legacy.argv

    # 4. no-clock standalone placement omits unified QoR & --rt-config flags.
    workspace.parameters.data["_flow"] = {"no_clock": True}
    pl_noclock = plan("placement", opt, _opensta_caps())
    assert _options(pl_noclock, "--mode") == ["placement"]
    for flag in (
        "--rt-config",
        "--phase2-engine",
        "--phase2-max-cones",
        "--enable-two-tier-hfn",
        "--cone-opt-windows",
        "--cone-opt-area-budget",
        "--max-fanout",
        "--max-utilization",
    ):
        assert flag not in pl_noclock.argv
    workspace.parameters.data.pop("_flow")

    # 5. routing uses resident DR by default and supports fresh / verified-native-gr alias.
    for opt_cfg, expected_dr in (
        ({}, "resident"),
        ({"placeopt": {"dr_mode": "fresh"}}, "fresh"),
        ({"placeopt": {"dr_mode": "resident"}}, "resident"),
        ({"placeopt": {"dr_mode": "verified-native-gr"}}, "verified-native-gr"),
        ({"placeopt": {"dr_mode": "verified_native_gr"}}, "verified-native-gr"),
    ):
        rt = plan("routing", opt_cfg, _opensta_caps())
        assert _options(rt, "--dr-mode") == [expected_dr]
        assert rt.effective_params["dr_mode"] == expected_dr
        assert "--phase2-engine" not in rt.argv


@pytest.mark.parametrize(
    ("step_name", "opt_cfg", "match"),
    [
        ("routing", {"placeopt": {"dr_mode": "skip"}}, "dr_mode"),
        ("routing", {"placeopt": {"dr_mode": "none"}}, "dr_mode"),
        ("routing", {"placeopt": {"enable_wcl_setup_guard": "false"}}, "enable_wcl_setup_guard"),
        ("placement", {"max_fanout": 0}, "max_fanout"),
        ("placement", {"max_fanout": -4}, "max_fanout"),
        ("placement", {"max_fanout": True}, "max_fanout"),
        ("placement", {"max_utilization": 0.0}, "max_utilization"),
        ("placement", {"max_utilization": 1.5}, "max_utilization"),
        ("placement", {"max_utilization": float("nan")}, "max_utilization"),
        ("placement", {"placeopt": {"phase2_engine": "unknown"}}, "phase2_engine"),
        ("placement", {"placeopt": {"phase2_max_cones": 0}}, "phase2_max_cones"),
        ("placement", {"placeopt": {"cone_opt_windows": 0}}, "cone_opt_windows"),
        ("placement", {"placeopt": {"cone_opt_area_budget": 0.3}}, "cone_opt_area_budget"),
        ("placement", {"placeopt": {"cone_opt_area_budget": -0.01}}, "cone_opt_area_budget"),
        ("placement", {"placeopt": {"enable_two_tier_hfn": "yes"}}, "enable_two_tier_hfn"),
    ],
)
def test_invalid_placeopt_cli_controls_fail_closed(workspace, make_step, step_name, opt_cfg, match):
    with pytest.raises(ValueError, match=match):
        build_invocation_plan(
            workspace,
            make_step(step_name),
            binary="ecc-placeopt",
            placement_config={"target_density": 0.6},
            optimization_config=opt_cfg,
            scenarios=ScenarioInputs(),
            capabilities=_opensta_caps(),
        )


def test_certified_flags_recorded_in_parameter_consumption_receipt(
    workspace, step, tool, placement_runner, db_engine, pinned_opensta_manifest, placement_telemetry
):
    workspace.parameters.data.update({"place.gpu": 0, "run_analysis": False})
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        report = adapter.execute_workspace_step(tool, workspace, step, None)
    assert report.status == "ok"
    receipt = json.loads((step.directory / "analysis/parameter-consumption.v1.json").read_text())
    by_param = {r["param"]: (r["cli_flag"], r["value"]) for r in receipt["records"]}
    assert by_param["placeopt.phase2_engine"] == ("--phase2-engine", "physyn")
    assert by_param["placeopt.phase2_max_cones"] == ("--phase2-max-cones", 10)
    assert by_param["placeopt.enable_two_tier_hfn"] == ("--enable-two-tier-hfn", True)
    assert by_param["placeopt.cone_opt_windows"] == ("--cone-opt-windows", 2)
    assert by_param["placeopt.cone_opt_area_budget"] == ("--cone-opt-area-budget", 0.03)


def test_wcl_guard_routing_consumption(
    workspace,
    make_step,
    tool,
    placement_runner,
    db_engine,
    pinned_opensta_manifest,
    placement_telemetry,
    wcl_library,
):
    wcl_library.touch()
    step = make_step("routing")
    placement_telemetry["terminal_stage"] = "detailed_route"
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        report = adapter.execute_workspace_step(tool, workspace, step, None)
    assert report.status == "ok"
    receipt = json.loads((step.directory / "analysis/parameter-consumption.v1.json").read_text())
    assert [
        (row["cli_flag"], row["value"])
        for row in receipt["records"]
        if row["param"] == "placeopt.enable_wcl_setup_guard"
    ] == [("--post-gr-setup-lib", True)]


def test_pdk_override_macro_and_io_hold_libs_preserved(workspace, step):
    """Extra pdk.overrides.libs macros and ICS55 v2 FF IO libs are forwarded cleanly."""
    lib_dir = workspace.pdk.root / "lib"
    lib_dir.mkdir(parents=True)
    std_tt = lib_dir / "ics55_tt_v1p2_25c_basic_nldm.lib"
    std_ff = lib_dir / "ics55_ff_v1p32_-40c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ff = lib_dir / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    sram_lib = lib_dir / "sram_4096x64.lib"
    for path in (std_tt, std_ff, io_tt, io_ff, sram_lib):
        path.write_text("library(x) {}\n", encoding="utf-8")

    workspace.config[StepEnum.STA.value].write_text(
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
    workspace.pdk.libs = [std_tt, io_tt, sram_lib]
    workspace.pdk.version = "v2"

    opt = {
        "setup_stage": {"global_routing_rc": {"corner": "TYP/Cworst"}},
        "hold_stage": {
            "global_routing_rc": {
                "corner": "MIN/Cbest",
                "layers": {"MET1": {"resistance_ohm_per_um": 1.0, "capacitance_pf_per_um": 0.0001}},
                "vias": {"VIA1": {"resistance_ohm": 2.0}},
            }
        },
    }
    inputs = build_scenario_inputs(workspace, step, optimization=opt)
    assert std_tt in inputs.setup_libs
    assert io_tt in inputs.setup_libs
    assert sram_lib in inputs.setup_libs
    assert std_ff in inputs.min_libs
    assert io_ff in inputs.min_libs
    assert sram_lib in inputs.min_libs
    assert std_tt not in inputs.min_libs
    assert io_tt not in inputs.min_libs


def test_late_libs_prefer_configured_setup_corner_match_ss_io_and_block_ss_leakage(
    workspace, make_step
):
    """Multi-corner ICS55 v2 picks WCL/MAX SS libs, matches SS IO, and keeps PLL overrides."""
    lib_dir = workspace.pdk.root / "lib"
    lib_dir.mkdir(parents=True)
    step = make_step("routing")
    workspace.pdk.sdc = workspace.directory / "custom.sdc"
    workspace.pdk.sdc.touch()
    std_ss = lib_dir / "ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
    std_wcl = lib_dir / "ICsprout55_9TSVT_ss_v1p08_-40c_basic_nldm.lib"
    std_tt = lib_dir / "ICsprout55_9TSVT_tt_v1p2_25c_basic_nldm.lib"
    std_ff = lib_dir / "ICsprout55_9TSVT_ff_v1p32_-40c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ss = lib_dir / "ics55_io_ss_v1p08_v2p97_125c_nldm.lib"
    io_wcl = lib_dir / "ics55_io_ss_v1p08_v2p97_m40c_nldm.lib"
    io_ff = lib_dir / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    sram_ss = lib_dir / "sram_ss1p08v125c.lib"
    sram_tt = lib_dir / "sram_tt1p2v25c.lib"
    sram_ff = lib_dir / "sram_ff1p32vm40c.lib"
    pll_lib = lib_dir / "custom_pll.lib"
    for path in (
        std_ss,
        std_wcl,
        std_tt,
        std_ff,
        io_tt,
        io_ss,
        io_wcl,
        io_ff,
        sram_ss,
        sram_tt,
        sram_ff,
        pll_lib,
    ):
        path.write_text("library(x) {}\n", encoding="utf-8")

    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "temperature": 125, "path": [str(std_ss), str(sram_ss)]},
                    {"corner": "WCL", "temperature": -40, "path": [str(std_wcl), str(sram_ss)]},
                    {"corner": "TYP", "temperature": 25, "path": [str(std_tt), str(sram_tt)]},
                    {"corner": "MIN", "temperature": -40, "path": [str(std_ff), str(sram_ff)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    workspace.pdk.version = "v2"
    hold_rc = {
        "corner": "MIN_m40/Cbest",
        "layers": {"MET1": {"resistance_ohm_per_um": 1.0, "capacitance_pf_per_um": 0.0001}},
        "vias": {"VIA1": {"resistance_ohm": 2.0}},
    }
    opt_max = {
        "setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}},
        "hold_stage": {"global_routing_rc": hold_rc},
    }

    # Case 1: pdk.overrides.libs carries TT stdcell + TT IO + extra PLL lib.
    workspace.pdk.libs = [std_tt, io_tt, pll_lib]
    inputs_max = build_scenario_inputs(workspace, step, optimization=opt_max)
    assert inputs_max.setup_libs == (std_ss, sram_ss, io_ss, pll_lib)
    assert inputs_max.min_libs == (std_ff, sram_ff, io_ff, pll_lib)
    assert inputs_max.secondary_setup_libs == (std_wcl, sram_ss, io_wcl, pll_lib)
    assert inputs_max.secondary_setup_temp_c == -40.0

    disabled = {**opt_max, "placeopt": {"enable_wcl_setup_guard": False}}
    assert build_scenario_inputs(workspace, step, disabled) == replace(
        inputs_max,
        secondary_setup_libs=(),
        secondary_setup_temp_c=None,
        secondary_setup_sdc_path=None,
    )

    # Case 2: setup_stage targets WCL_m40/Cworst -> picks WCL stdcell & matching -40C SS IO.
    opt_wcl = {
        "setup_stage": {"global_routing_rc": {"corner": "WCL_m40/Cworst"}},
        "hold_stage": {"global_routing_rc": hold_rc},
    }
    inputs_wcl = build_scenario_inputs(workspace, step, optimization=opt_wcl)
    assert inputs_wcl.setup_libs == (std_wcl, sram_ss, io_wcl, pll_lib)
    assert (inputs_wcl.secondary_setup_libs, inputs_wcl.secondary_setup_temp_c) == ((), None)

    opt_typ = {**opt_max, "setup_stage": {"global_routing_rc": {"corner": "TYP/Cworst"}}}
    inputs_typ = build_scenario_inputs(workspace, step, opt_typ)
    assert inputs_typ.setup_libs == (std_tt, sram_tt, io_tt, pll_lib)
    assert (inputs_typ.secondary_setup_libs, inputs_typ.secondary_setup_temp_c) == ((), None)

    # Case 3: default ICS55 v2 workspace has SS stdcell in pdk.libs; must never leak into min_libs.
    workspace.pdk.libs = [std_ss, pll_lib]
    inputs_default_ss = build_scenario_inputs(workspace, step, optimization=opt_max)
    assert inputs_default_ss.setup_libs == (std_ss, sram_ss, pll_lib)
    assert inputs_default_ss.min_libs == (std_ff, sram_ff, pll_lib)
    assert std_ss not in inputs_default_ss.min_libs

    # Case 4: single-corner PDK without MAX group cleanly falls back to TYP.
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "TYP", "temperature": 25, "path": [str(std_tt)]}]}),
        encoding="utf-8",
    )
    workspace.pdk.libs = [std_tt, pll_lib]
    inputs_single = build_scenario_inputs(workspace, step, optimization=opt_max)
    assert inputs_single.setup_libs == (std_tt, pll_lib)
    assert inputs_single.min_libs == ()


@pytest.mark.parametrize(
    ("temperature", "expected"),
    [(-35, -35.0), ([True, float("inf"), float("nan"), 0, -30], 0.0), ([], -40.0), (None, -40.0)],
)
def test_secondary_setup_uses_matching_rc_group_temperature(workspace, temperature, expected):
    cold = workspace.pdk.root / "cold.lib"
    workspace.pdk.libs = []
    groups = [
        {"corner": "WCL", "path": ["generic.lib"], "temperature": -25},
        {
            "corner": "WCL",
            "rc_corner": "Cworst",
            "temperature": temperature,
            "path": [str(cold), str(cold)],
            "min_path": ["early.lib"],
        },
    ]
    config = {"setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}}}
    selected = select_secondary_setup_libs(workspace, groups, " max ", config)
    assert selected == ([cold], expected, "Cworst")


def test_scenario_rejects_invalid_wcl_guard(workspace, make_step):
    step = make_step("routing")
    with pytest.raises(ValueError, match="enable_wcl_setup_guard"):
        build_scenario_inputs(workspace, step, {"placeopt": {"enable_wcl_setup_guard": "false"}})


@pytest.fixture
def cold_setup(workspace):
    root = workspace.pdk.root
    return ScenarioInputs(
        sdc_path=root / "design.sdc",
        secondary_setup_libs=(root / "cold.lib", root / "io.lib"),
        secondary_setup_temp_c=-40.0,
    )


@pytest.mark.parametrize(
    ("stage", "caps", "native", "sdc"),
    [
        ("placement", _opensta_caps(), {}, True),
        ("cts", _opensta_caps(), {}, True),
        ("routing", _ista_caps(), {}, True),
        ("routing", None, {"sta_backend": "ista_inc"}, True),
        ("routing", _opensta_caps(), {"enable_wcl_setup_guard": False}, True),
        ("routing", _opensta_caps(), {}, False),
    ],
)
def test_inactive_guard_skips_missing_wcl(
    workspace, make_step, wcl_library, stage, caps, native, sdc
):
    if not sdc:
        workspace.pdk.sdc = None
    inputs = build_scenario_inputs(
        workspace, make_step(stage), {"placeopt": native}, capabilities=caps
    )
    assert (
        inputs.secondary_setup_libs,
        inputs.secondary_setup_temp_c,
        inputs.secondary_setup_sdc_path,
    ) == ((), None, None)


def test_wcl_without_signoff_scenario_uses_primary_sdc(workspace, make_step, wcl_library):
    wcl_library.touch()
    sta = workspace.config["sta"]
    config = json.loads(sta.read_text())
    del config["signoff"][0]["WCL"]
    sta.write_text(json.dumps(config))
    workspace.pdk.sdc = None
    generate_timing_scripts(workspace)
    inputs = build_scenario_inputs(workspace, make_step("routing"))
    assert inputs.secondary_setup_sdc_path == inputs.sdc_path


@pytest.mark.parametrize("generated", ["Cworst", "Cbest"])
def test_rc_specific_wcl_constraints(workspace, make_step, wcl_library, generated):
    wcl_library.touch()
    sta = workspace.config["sta"]
    config = json.loads(sta.read_text())
    cold = config["liberty"][-1]
    cold["rc_corner"] = "Cworst"
    config["liberty"].append({**cold, "rc_corner": "Cbest", "path": ["other.lib"]})
    config["signoff"][0]["WCL"] = [generated]
    sta.write_text(json.dumps(config))
    workspace.pdk.sdc = None
    generate_timing_scripts(workspace)
    opt = {"setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}}}
    step = make_step("routing")
    if generated == "Cbest":
        with pytest.raises(ValueError, match="WCL/Cworst"):
            build_scenario_inputs(workspace, step, opt)
        return
    inputs = build_scenario_inputs(workspace, step, opt)
    assert inputs.secondary_setup_libs == (wcl_library,)
    assert inputs.secondary_setup_temp_c == -40
    expected = workspace.directory / "origin/post_CTS/WCL_m40_Cworst.tcl"
    assert inputs.secondary_setup_sdc_path == expected


def test_active_guard_requires_wcl(workspace, make_step, wcl_library):
    with pytest.raises(ValueError, match=wcl_library.name):
        build_scenario_inputs(
            workspace,
            make_step("routing"),
            {"placeopt": {"enable_wcl_setup_guard": True}},
            capabilities=_opensta_caps(),
        )


@pytest.mark.parametrize("stage1b", [False, True], ids=["b252a2ce", "stage1b"])
@pytest.mark.parametrize(
    ("rc", "expected"),
    [
        (None, "custom.sdc.ecc.tcl"),
        ("Cworst", "WCL_m40_Cworst.tcl"),
        ("Cbest", "WCL_m40_Cbest.tcl"),
        ("RCworst", "WCL_m40_Cworst.tcl"),
    ],
)
def test_opensta_routing_wcl_guard(
    workspace, make_step, wcl_library, pinned_opensta_manifest, stage1b, rc, expected
):
    if stage1b:
        manifest = Path(__file__).parent / "fixtures/stage1b-build-manifest.json"
        pinned_opensta_manifest.write_bytes(manifest.read_bytes())
    caps = probe_capabilities()
    assert caps.version == ("0.2.0" if stage1b else "0.1.0")
    assert caps.supports_post_gr_setup_temp_c is stage1b
    wcl_library.touch()
    opt = {}
    if rc:
        workspace.pdk.sdc = None
        generate_timing_scripts(workspace)
        opt = {"setup_stage": {"global_routing_rc": {"corner": f"MAX_125/{rc}"}}}
    step = make_step("routing")
    inputs = build_scenario_inputs(workspace, step, opt, capabilities=caps)
    post = workspace.directory / "origin/post_CTS"
    plan = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={},
        optimization_config=opt,
        scenarios=inputs,
        capabilities=caps,
    )
    assert _options(plan, "--mode") == ["route_opt_unified"]
    assert plan.effective_params["enable_wcl_setup_guard"] is True
    assert _options(plan, "--sdc") == [str(post / ("TYP_25_TYPICAL.tcl" if rc else expected))]
    assert _options(plan, "--post-gr-setup-sdc") == [str(post / expected)]
    assert _options(plan, "--post-gr-setup-lib") == [str(wcl_library)]
    assert _options(plan, "--post-gr-setup-temp-c") == (["-40.0"] if stage1b else [])


@pytest.mark.parametrize(
    ("stage", "native", "overrides"),
    [
        ("placement", {}, {}),
        ("cts", {}, {}),
        ("routing", {"sta_backend": "ista_inc"}, {}),
        ("routing", {"enable_wcl_setup_guard": False}, {}),
        ("routing", {}, {"sdc_path": None}),
        ("routing", {}, {"secondary_setup_libs": ()}),
    ],
)
def test_wcl_guard_omitted(workspace, make_step, cold_setup, stage, native, overrides):
    plan = build_invocation_plan(
        workspace,
        make_step(stage),
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": native},
        scenarios=replace(cold_setup, **overrides),
        capabilities=_opensta_caps(),
    )
    assert not any(arg.startswith("--post-gr-setup-") for arg in plan.argv)
    if stage == "routing":
        assert plan.effective_params["enable_wcl_setup_guard"] is native.get(
            "enable_wcl_setup_guard", True
        )


def test_rcx_preroute_captab_auto_discovery_temperature_and_provenance(workspace, make_step):
    """Auto-discover OPEN_CAPTAB preRoute tables, STA/RCX temps, SHA-256 provenance, and guards."""
    tech_dir = workspace.pdk.root / "techfile"
    signoff_dir = tech_dir / "signoff"
    preroute_dir = tech_dir / "preRoute"
    signoff_dir.mkdir(parents=True)
    preroute_dir.mkdir(parents=True)

    corners = []
    for corner_name in ("TYP", "RCbest", "RCworst", "Cbest", "Cworst"):
        (signoff_dir / f"demo_{corner_name}.captab").write_text(
            "SIGNOFF_2P5D_PATTERN_TABLE\n", encoding="utf-8"
        )
        (preroute_dir / f"demo_{corner_name}.captab").write_text(
            f"# OpenCapTab 1.0 ({corner_name})\nFORMAT   OPEN_CAPTAB 1.0\nTEMP_C   25.0\n",
            encoding="utf-8",
        )

        corners.append(
            {
                "name": "TYPICAL" if corner_name == "TYP" else corner_name,
                "temperature": [25] if corner_name == "TYP" else [-40, 125],
                "captab_file": str(signoff_dir / f"demo_{corner_name}.captab"),
            }
        )
    workspace.config[StepEnum.RCX.value].write_text(json.dumps({"corners": corners}))
    std_max = workspace.pdk.root / "std_max.lib"
    std_wcl = workspace.pdk.root / "std_wcl.lib"
    std_min = workspace.pdk.root / "std_min.lib"
    for lib in (std_max, std_wcl, std_min):
        lib.write_text("library(x) {}\n", encoding="utf-8")
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "temperature": 125, "path": [str(std_max)]},
                    {"corner": "WCL", "temperature": -40, "path": [str(std_wcl)]},
                    {"corner": "MIN", "temperature": -40, "path": [str(std_min)]},
                ]
            }
        ),
        encoding="utf-8",
    )

    step = make_step(StepEnum.ROUTING.value)
    inputs = build_scenario_inputs(
        workspace, step, optimization={"placeopt": {"auto_captbl": True}}
    )
    expected_late = (preroute_dir / "demo_Cworst.captab").resolve()
    expected_early = (preroute_dir / "demo_Cbest.captab").resolve()
    assert inputs.late_captbl == expected_late
    assert inputs.early_res_captbl == expected_early
    assert inputs.early_captbl is None
    assert inputs.late_temp_c == 125.0
    assert inputs.early_temp_c == -40.0
    assert inputs.rc_provenance == {
        "late": {
            "mode": "captbl",
            "path": str(expected_late),
            "sha256": hashlib.sha256(expected_late.read_bytes()).hexdigest(),
        },
        "early": {
            "mode": "early_res_captbl",
            "path": str(expected_early),
            "sha256": hashlib.sha256(expected_early.read_bytes()).hexdigest(),
        },
        "allow_rc_fallback": False,
    }
    plan = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": {"auto_captbl": True}},
        scenarios=inputs,
        capabilities=_opensta_caps(),
    )
    assert _options(plan, "--strict-captbl") == ["1"]
    assert _options(plan, "--late-temp-c") == ["125.0"]
    assert _options(plan, "--early-temp-c") == ["-40.0"]

    # When setup_stage targets WCL, late_temp_c tracks the selected WCL STA temperature (-40.0).
    inputs_wcl = build_scenario_inputs(
        workspace,
        step,
        optimization={
            "setup_stage": {"global_routing_rc": {"corner": "WCL_m40/Cworst"}},
            "placeopt": {"auto_captbl": True},
        },
    )
    assert inputs_wcl.late_temp_c == -40.0

    # Corner fallback (no Cworst/Cbest -> RCworst) and RCX temperature fallback when STA has none.
    workspace.config[StepEnum.RCX.value].write_text(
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
                        "captab_file": str(signoff_dir / "demo_RCworst.captab"),
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "TYP", "path": [str(std_max)]}]}),
        encoding="utf-8",
    )
    inputs_fb = build_scenario_inputs(
        workspace, step, optimization={"placeopt": {"auto_captbl": True}}
    )
    expected_rcworst = (preroute_dir / "demo_RCworst.captab").resolve()
    assert inputs_fb.late_captbl == expected_rcworst
    assert inputs_fb.early_res_captbl == expected_rcworst
    assert inputs_fb.late_temp_c == 110.0
    assert inputs_fb.early_temp_c == -20.0

    # Signoff-only files without FORMAT OPEN_CAPTAB are rejected fail-closed unless opted in.
    for path in preroute_dir.glob("*.captab"):
        path.unlink()
    with pytest.raises(ValueError, match="allow_rc_fallback"):
        build_scenario_inputs(workspace, step, optimization={"placeopt": {"auto_captbl": True}})
    inputs_allowed = build_scenario_inputs(
        workspace,
        step,
        optimization={"placeopt": {"auto_captbl": True, "allow_rc_fallback": True}},
    )
    assert inputs_allowed.late_captbl is None
    assert inputs_allowed.early_res_captbl is None
    assert inputs_allowed.rc_provenance == {
        "late": {"mode": "lef_rc"},
        "early": {"mode": "lef_rc"},
        "allow_rc_fallback": True,
    }

    # Explicit overrides always win over RCX auto-discovery.
    explicit_late = workspace.pdk.root / "late.captbl"
    explicit_early = workspace.pdk.root / "early.captbl"
    explicit_late.write_text("explicit late\n", encoding="utf-8")
    explicit_early.write_text("explicit early\n", encoding="utf-8")
    inputs_ov = build_scenario_inputs(
        workspace,
        step,
        optimization={
            "placeopt": {
                "auto_captbl": True,
                "captbl": str(explicit_late),
                "early_captbl": str(explicit_early),
                "late_temp_c": 85,
                "early_temp_c": 0,
            }
        },
    )
    assert inputs_ov.late_captbl == explicit_late.resolve()
    assert inputs_ov.early_captbl == explicit_early.resolve()
    assert inputs_ov.early_res_captbl is None
    assert inputs_ov.late_temp_c == 85.0
    assert inputs_ov.early_temp_c == 0.0
