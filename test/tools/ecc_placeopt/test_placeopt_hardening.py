"""Regression tests for PlaceOpt Liberty/macro filtering, RC CapTable strictness, and CLI parity."""

import contextlib
import json
from pathlib import Path

import pytest

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.params import build_config_overrides, parse_cli_overrides, resolve_parameters
from chipcompiler.runtime.protocol.termination import active_attempt_id
from chipcompiler.runtime.spi.tool import active_managed_runner
from chipcompiler.tools import ecc
from chipcompiler.tools.ecc_placeopt import adapter
from chipcompiler.tools.ecc_placeopt.artifacts import _read_telemetry
from chipcompiler.tools.ecc_placeopt.config import write_step_config
from chipcompiler.tools.ecc_placeopt.modes import build_invocation_plan
from chipcompiler.tools.ecc_placeopt.rc_tables import is_preroute_captable_file
from chipcompiler.tools.ecc_placeopt.scenarios import ScenarioInputs, build_scenario_inputs
from chipcompiler.tools.ecc_placeopt.telemetry import (
    parse_telemetry_file,
    validate_step_completion_gate,
)
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities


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


def _hold_rc() -> dict:
    return {
        "corner": "MIN_m40/Cbest",
        "layers": {"MET1": {"resistance_ohm_per_um": 1.0, "capacitance_pf_per_um": 0.0001}},
        "vias": {"VIA1": {"resistance_ohm": 2.0}},
    }


def test_mpc_harden_alias_excluded_while_distinct_and_same_basename_macros_preserved(
    workspace, step
):
    """MPC harden aliases never override corner macro models; distinct macros survive."""
    std_ss = workspace.pdk.root / "ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
    std_ff = workspace.pdk.root / "ICsprout55_9TSVT_ff_v1p32_-40c_basic_nldm.lib"
    std_ss.write_text("library(std_ss) { cell(INVX1) {} }\n", encoding="utf-8")
    std_ff.write_text("library(std_ff) { cell(INVX1) {} }\n", encoding="utf-8")

    # Case 1: MPC harden layout with timing_models/manifest.json.
    mpc_dir = workspace.directory / "handoff/case1"
    tm_dir = mpc_dir / "timing_models"
    tm_dir.mkdir(parents=True)
    harden_alias = mpc_dir / "case1_counter_harden.lib"
    corner_max = tm_dir / "case1_counter_max.lib"
    corner_min = tm_dir / "case1_counter_min.lib"
    harden_alias.write_text("library(alias) { cell(case1_counter) {} }\n", encoding="utf-8")
    corner_max.write_text("library(max) { cell(case1_counter) {} }\n", encoding="utf-8")
    corner_min.write_text("library(min) { cell(case1_counter) {} }\n", encoding="utf-8")
    (tm_dir / "manifest.json").write_text(
        json.dumps(
            {
                "models": [
                    {"corner": "MAX", "path": "case1_counter_max.lib"},
                    {"corner": "MIN", "path": "case1_counter_min.lib"},
                ]
            }
        ),
        encoding="utf-8",
    )

    # Case 2: cell-name overlap WITHOUT manifest.json.
    nomf_alias = workspace.directory / "handoff/case2_harden.lib"
    nomf_max = workspace.directory / "handoff/case2_max.lib"
    nomf_min = workspace.directory / "handoff/case2_min.lib"
    nomf_alias.write_text("library(a) { /* comment */ cell (case2_alu) {} }\n", encoding="utf-8")
    nomf_max.write_text("library(b) { cell(case2_alu) {} }\n", encoding="utf-8")
    nomf_min.write_text("library(c) { cell(case2_alu) {} }\n", encoding="utf-8")

    # Case 3: two distinct external macros sharing identical basename "model.lib".
    macro_a = workspace.directory / "macros/a/model.lib"
    macro_b = workspace.directory / "macros/b/model.lib"
    macro_a.parent.mkdir(parents=True)
    macro_b.parent.mkdir(parents=True)
    macro_a.write_text("library(ma) { cell(PLL_A) {} }\n", encoding="utf-8")
    macro_b.write_text("library(mb) { cell(SRAM_B) {} }\n", encoding="utf-8")

    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": [str(std_ss), str(corner_max), str(nomf_max)]},
                    {"corner": "MIN", "path": [str(std_ff), str(corner_min), str(nomf_min)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    workspace.pdk.libs = [std_ss, harden_alias, nomf_alias, macro_a, macro_b]
    opt = {
        "setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}},
        "hold_stage": {"global_routing_rc": _hold_rc()},
    }
    inputs = build_scenario_inputs(workspace, step, optimization=opt)
    assert harden_alias not in inputs.setup_libs
    assert harden_alias not in inputs.min_libs
    assert nomf_alias not in inputs.setup_libs
    assert nomf_alias not in inputs.min_libs
    assert inputs.setup_libs == (std_ss, corner_max, nomf_max, macro_a, macro_b)
    assert inputs.min_libs == (std_ff, corner_min, nomf_min, macro_a, macro_b)


def test_partial_sta_min_never_leaks_other_vt_ss_stdcells_into_min_libs(workspace, step):
    """Multi-VT SS std cells in pdk.libs never leak into --min-lib when omitted from STA."""
    std_dir = workspace.pdk.root / "STD_cell/lib"
    std_dir.mkdir(parents=True)
    lvt_ss = std_dir / "ics55_LLSC_H7CL_ss_1p08v_125c.lib"
    hvt_ss = std_dir / "ics55_LLSC_H7CH_ss_1p08v_125c.lib"
    hvt_ff = std_dir / "ics55_LLSC_H7CH_ff_1p32v_m40c.lib"
    custom_std = workspace.pdk.root / "ICsprout55_9TLVT_ss_v1p08_125c_basic_nldm.lib"
    pll = workspace.pdk.root / "custom_pll.lib"
    for path in (lvt_ss, hvt_ss, hvt_ff, custom_std, pll):
        path.write_text("library(x) {}\n", encoding="utf-8")

    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": [str(hvt_ss)]},
                    {"corner": "MIN", "path": [str(hvt_ff)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    alias = workspace.pdk.root / "libs/lvt.lib"
    alias.parent.mkdir()
    alias.symlink_to(lvt_ss)
    workspace.pdk.libs = [alias, lvt_ss, hvt_ss, custom_std, pll]
    opt = {
        "setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}},
        "hold_stage": {"global_routing_rc": _hold_rc()},
    }
    inputs = build_scenario_inputs(workspace, step, optimization=opt)
    assert inputs.min_libs == (hvt_ff, pll)
    assert lvt_ss not in inputs.min_libs
    assert hvt_ss not in inputs.min_libs
    assert custom_std not in inputs.min_libs


def test_setup_io_coverage_is_scoped_to_selected_group_and_fails_closed_on_missing_or_ambiguous(
    workspace, step
):
    """IO in TYP does not suppress MAX IO resolution; missing/ambiguous SS IO fails closed."""
    lib_dir = workspace.pdk.root / "lib"
    lib_dir.mkdir(parents=True)
    std_ss = lib_dir / "ICsprout55_9TSVT_ss_v1p08_125c_basic_nldm.lib"
    std_ss_wcl = lib_dir / "ICsprout55_9TSVT_ss_v1p08_-40c_basic_nldm.lib"
    std_tt = lib_dir / "ICsprout55_9TSVT_tt_v1p2_25c_basic_nldm.lib"
    io_tt = lib_dir / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    io_ss = lib_dir / "ics55_io_ss_v1p08_v2p97_125c_nldm.lib"
    for path in (std_ss, std_ss_wcl, std_tt, io_tt, io_ss):
        path.write_text("library(x) {}\n", encoding="utf-8")

    workspace.pdk.version = "v2"
    workspace.pdk.libs = [std_tt, io_tt]
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "path": [str(std_ss)]},
                    {"corner": "TYP", "path": [str(std_tt), str(io_tt)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    opt = {"setup_stage": {"global_routing_rc": {"corner": "MAX_125/Cworst"}}}
    inputs = build_scenario_inputs(workspace, step, optimization=opt)
    assert inputs.setup_libs == (std_ss, io_ss)

    # Ambiguous SS IO match fails closed.
    io_ss_dup = lib_dir / "ics55_io_ss_v1p08_v2p970_125c_nldm.lib"
    io_ss_dup.write_text("library(x) {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"2 matching SS IO libraries.*MAX path"):
        build_scenario_inputs(workspace, step, optimization=opt)
    io_ss_dup.unlink()

    # Missing SS IO match fails closed instead of silently injecting TT IO.
    io_ss.unlink()
    with pytest.raises(ValueError, match=r"0 matching SS IO libraries.*MAX path"):
        build_scenario_inputs(workspace, step, optimization=opt)

    # Ambiguous slow std-cell corners inside MAX group fail closed.
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps({"liberty": [{"corner": "MAX", "path": [str(std_ss), str(std_ss_wcl)]}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unique PlaceOpt setup SS corner"):
        build_scenario_inputs(workspace, step, optimization=opt)


def test_setup_corner_fallback_prefers_wcl_over_typ_when_max_absent(workspace, step):
    """When MAX is absent and no explicit corner matches, WCL is selected ahead of TYP."""
    std_wcl = workspace.pdk.root / "std_wcl.lib"
    std_typ = workspace.pdk.root / "std_typ.lib"
    std_wcl.write_text("library(w) {}\n", encoding="utf-8")
    std_typ.write_text("library(t) {}\n", encoding="utf-8")
    workspace.pdk.libs = [std_typ]
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "temperature": 25, "path": [str(std_typ)]},
                    {"corner": "WCL", "temperature": -40, "path": [str(std_wcl)]},
                ]
            }
        ),
        encoding="utf-8",
    )
    inputs = build_scenario_inputs(workspace, step, optimization={})
    assert inputs.setup_libs == (std_wcl,)


def test_rcx_auto_discovery_never_substitutes_opposite_corner_and_validates_headers(
    workspace, step
):
    """Cbest-only fails late, Cworst-only fails early, TYPICAL passes, headers match C++."""
    tech = workspace.pdk.root / "techfile"
    signoff = tech / "signoff"
    preroute = tech / "preRoute"
    signoff.mkdir(parents=True)
    preroute.mkdir(parents=True)

    cbest = preroute / "demo_Cbest.captab"
    cworst = preroute / "demo_Cworst.captab"
    typical = preroute / "demo_TYP.captab"
    cbest.write_text("FORMAT OPEN_CAPTAB 1.0\n", encoding="utf-8")
    cworst.write_text("FORMAT OPEN_CAPTAB 1.0\n", encoding="utf-8")
    typical.write_text("FORMAT OPEN_CAPTAB 1.0\n", encoding="utf-8")

    # Cbest-only cannot satisfy late corner.
    workspace.config[StepEnum.RCX.value].write_text(
        json.dumps({"corners": [{"name": "Cbest", "captab_file": str(cbest)}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="allow_rc_fallback"):
        build_scenario_inputs(workspace, step, optimization={"placeopt": {"auto_captbl": True}})

    # Cworst-only cannot satisfy early corner.
    workspace.config[StepEnum.RCX.value].write_text(
        json.dumps({"corners": [{"name": "Cworst", "captab_file": str(cworst)}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="allow_rc_fallback"):
        build_scenario_inputs(workspace, step, optimization={"placeopt": {"auto_captbl": True}})

    # Single-corner TYPICAL cleanly satisfies both late and early.
    workspace.config[StepEnum.RCX.value].write_text(
        json.dumps(
            {"corners": [{"name": "TYPICAL", "temperature": [25], "captab_file": str(typical)}]}
        ),
        encoding="utf-8",
    )
    inputs_typ = build_scenario_inputs(
        workspace, step, optimization={"placeopt": {"auto_captbl": True}}
    )
    assert inputs_typ.late_captbl == typical.resolve()
    assert inputs_typ.early_res_captbl == typical.resolve()
    assert inputs_typ.late_temp_c == 25.0
    assert inputs_typ.early_temp_c == 25.0

    # Header detection parity with C++ captbl_3d_model.cpp.
    comment_only = signoff / "comment_only.captab"
    comment_only.write_text("# BASIC_CAP_TABLE\nSIGNOFF_DATA\n", encoding="utf-8")
    v2_header = signoff / "v2.captab"
    v2_header.write_text("FORMAT OPEN_CAPTAB 2.0\n", encoding="utf-8")
    deep_lowercase = preroute / "deep_lower.captab"
    deep_lowercase.write_text(
        "".join(f"# comment {i}\n" for i in range(25)) + "format   open_captab 1.0 # trailing\n",
        encoding="utf-8",
    )
    assert not is_preroute_captable_file(comment_only)
    assert not is_preroute_captable_file(v2_header)
    assert is_preroute_captable_file(deep_lowercase)


def test_explicit_captbl_temperature_does_not_inherit_unrelated_rcx_or_max_sta(workspace, step):
    """Explicit TYP/custom CapTables never borrow 125C from unrelated Cworst or MAX entries."""
    typ_tbl = workspace.pdk.root / "typ.captab"
    cworst_tbl = workspace.pdk.root / "cworst.captab"
    unlisted_tbl = workspace.pdk.root / "custom.captab"
    for path in (typ_tbl, cworst_tbl, unlisted_tbl):
        path.write_text("FORMAT OPEN_CAPTAB 1.0\n", encoding="utf-8")

    workspace.config[StepEnum.RCX.value].write_text(
        json.dumps(
            {
                "corners": [
                    {"name": "Cworst", "temperature": [-40, 125], "captab_file": str(cworst_tbl)},
                    {"name": "TYPICAL", "temperature": [25], "captab_file": str(typ_tbl)},
                ]
            }
        ),
        encoding="utf-8",
    )
    std_typ = workspace.pdk.root / "std_typ.lib"
    std_max = workspace.pdk.root / "std_max.lib"
    std_typ.write_text("library(t) {}\n", encoding="utf-8")
    std_max.write_text("library(m) {}\n", encoding="utf-8")
    workspace.config[StepEnum.STA.value].write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "TYP", "path": [str(std_typ)]},
                    {"corner": "MAX", "temperature": 125, "path": [str(std_max)]},
                ]
            }
        ),
        encoding="utf-8",
    )

    # Selected TYP corner has no STA temp; explicit TYP CapTable uses its own 25C, not MAX 125C.
    inputs = build_scenario_inputs(
        workspace,
        step,
        optimization={
            "setup_stage": {"global_routing_rc": {"corner": "TYP/Cworst"}},
            "placeopt": {"captbl": str(typ_tbl)},
        },
    )
    assert inputs.late_temp_c == 25.0

    # Explicit unlisted CapTable without STA temp falls back to 25C rather than Cworst's 125C.
    workspace.config[StepEnum.STA.value].write_text(json.dumps({"liberty": []}), encoding="utf-8")
    inputs_unlisted = build_scenario_inputs(
        workspace, step, optimization={"placeopt": {"captbl": str(unlisted_tbl)}}
    )
    assert inputs_unlisted.late_temp_c == 25.0


@pytest.mark.parametrize("field", ["auto_captbl", "allow_rc_fallback"])
def test_boolean_rc_flags_reject_string_false(workspace, step, field):
    with pytest.raises(ValueError, match=field):
        build_scenario_inputs(workspace, step, optimization={"placeopt": {field: "false"}})


def test_rc_fallback_gate_reconciliation_and_strict_captbl_provenance(
    workspace, make_step, tmp_path
):
    """Authorized fallback passes native tech_lef_fallback; strict mode rejects missing RC."""
    step = make_step(StepEnum.ROUTING.value)
    late_tbl = workspace.pdk.root / "late.captab"
    late_tbl.write_text("FORMAT OPEN_CAPTAB 1.0\n", encoding="utf-8")

    # 1. Authorized fallback passes completion gate and _read_telemetry.
    tel_path = tmp_path / "fallback_tel.json"
    tel_path.write_text(
        json.dumps(
            {
                "completed": True,
                "terminal_stage": "detailed_route",
                "rc_provenance": "tech_lef_fallback",
            }
        ),
        encoding="utf-8",
    )
    parsed = parse_telemetry_file(tel_path)
    assert validate_step_completion_gate("routing", parsed, allow_rc_fallback=False) == [
        "Unauthorized RC fallback"
    ]
    assert validate_step_completion_gate("routing", parsed, allow_rc_fallback=True) == []

    fallback_scenarios = build_scenario_inputs(
        workspace,
        step,
        optimization={"placeopt": {"auto_captbl": True, "allow_rc_fallback": True}},
    )
    plan_allow = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": {"auto_captbl": True, "allow_rc_fallback": True}},
        scenarios=fallback_scenarios,
        capabilities=_opensta_caps(),
    )
    plan_allow.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
    plan_allow.telemetry_path.write_text(tel_path.read_text(encoding="utf-8"), encoding="utf-8")
    assert _read_telemetry(workspace, plan_allow).terminal_stage == "detailed_route"

    # 2. Strict CapTable request rejects missing / not_initialized native RC provenance.
    strict_scenarios = build_scenario_inputs(
        workspace, step, optimization={"placeopt": {"captbl": str(late_tbl)}}
    )
    plan_strict = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={"placeopt": {"captbl": str(late_tbl)}},
        scenarios=strict_scenarios,
        capabilities=_opensta_caps(),
    )
    plan_strict.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
    for bad_prov in (None, "not_initialized"):
        payload = {"completed": True, "terminal_stage": "detailed_route"}
        if bad_prov is not None:
            payload["rc_provenance"] = bad_prov
        plan_strict.telemetry_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(StepDiagnosticError, match="Unauthorized late RC fallback"):
            _read_telemetry(workspace, plan_strict)


def test_cli_schema_dr_mode_normalization_uint32_bound_and_exact_float_format(workspace, make_step):
    """CLI normalizes verified_native_gr, enforces uint32_t bound, keeps float precision."""
    parsed, parse_errors = parse_cli_overrides(["placeopt.dr_mode=verified_native_gr"])
    assert parse_errors == []
    resolved, resolve_errors = resolve_parameters(cli_overrides=parsed)
    assert resolve_errors == []
    overrides = build_config_overrides(resolved)
    assert overrides["optimization"]["placeopt"]["dr_mode"] == "verified-native-gr"

    with pytest.raises(ValueError, match="phase2_max_cones"):
        build_invocation_plan(
            workspace,
            make_step(StepEnum.PLACEMENT.value),
            binary="ecc-placeopt",
            placement_config={"target_density": 0.6},
            optimization_config={"placeopt": {"phase2_max_cones": 0x100000000}},
            scenarios=ScenarioInputs(),
            capabilities=_opensta_caps(),
        )

    plan = build_invocation_plan(
        workspace,
        make_step(StepEnum.PLACEMENT.value),
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={
            "max_utilization": 0.9999999,
            "placeopt": {"cone_opt_area_budget": 0.0123456789},
        },
        scenarios=ScenarioInputs(),
        capabilities=_opensta_caps(),
    )
    assert _options(plan, "--max-utilization") == ["0.9999999"]
    assert _options(plan, "--cone-opt-area-budget") == ["0.0123456789"]


@pytest.mark.parametrize("workspace", ["v2"], indirect=True)
@pytest.mark.parametrize("name", ["macro_placement", "placement"])
def test_standalone_completion_without_rc(
    workspace,
    make_step,
    tool,
    placement_runner,
    installed_binary,
    db_engine,
    placement_telemetry,
    name,
):
    workspace.parameters.data.update(
        {"_flow": {"no_clock": name == "placement"}, "run_analysis": False, "place.gpu": 0}
    )
    step = make_step(name)
    placement_telemetry.clear()
    placement_telemetry.update(
        mode=name,
        completed=True,
        terminal_stage=name,
        executed=True,
        legal=True,
        legal_violations=0,
        sta_backend="none",
        rc_provenance="",
    )
    with active_attempt_id("attempt"), active_managed_runner(placement_runner):
        report = adapter.execute_workspace_step(tool, workspace, step, None)
    assert report.status == "ok"
    effective = json.loads((step.directory / "analysis/effective-config.json").read_text())
    assert effective["mode"] == name
    assert effective["rc_provenance"] == {}
    assert not {"--lib", "--min-lib", "--captbl", "--strict-captbl", "--hold-margin"}.intersection(
        effective["argv"]
    )
    assert (
        json.loads((step.directory / "analysis/telemetry.json").read_text()) == placement_telemetry
    )


@pytest.mark.parametrize("name", ["macro_placement", "placement"])
def test_standalone_ignores_prebuilt_strict_scenarios(workspace, make_step, name):
    workspace.parameters.data["_flow"] = {"no_clock": True}
    plan = build_invocation_plan(
        workspace,
        make_step(name),
        binary="ecc-placeopt",
        placement_config={"target_density": 0.6},
        optimization_config={},
        scenarios=ScenarioInputs(
            late_captbl=workspace.directory / "late.tbl",
            rc_provenance={"late": {"mode": "captbl"}},
        ),
        capabilities=_opensta_caps(),
    )
    assert "--captbl" not in plan.argv and "--strict-captbl" not in plan.argv
    plan.telemetry_path.parent.mkdir(parents=True)
    payload = dict(
        mode=name,
        completed=True,
        executed=True,
        legal=True,
        legal_violations=0,
        sta_backend="none",
        rc_provenance="",
    )
    plan.telemetry_path.write_text(json.dumps(payload))
    assert _read_telemetry(workspace, plan).sta_backend == "none"


def test_manifest_alias_exclusion_preserves_unrelated_sibling(workspace, step):
    handoff = workspace.directory / "handoff"
    models = handoff / "timing_models"
    models.mkdir(parents=True)
    model = models / "max.lib"
    model.write_text("library(max) { cell(counter) {} }")
    (models / "manifest.json").write_text(json.dumps({"models": [{"path": "max.lib"}]}))
    alias = handoff / "counter_harden.lib"
    alias.hardlink_to(model)
    pll = handoff / "extra_pll.lib"
    pll.write_text("library(pll) { cell(extra_pll) {} }")
    workspace.pdk.libs = [alias, pll]
    groups = [{"corner": corner, "path": [str(model)]} for corner in ("MAX", "MIN")]
    workspace.config["sta"].write_text(json.dumps({"liberty": groups}))
    inputs = build_scenario_inputs(workspace, step, optimization={})
    assert inputs.setup_libs == inputs.min_libs == (model, pll)

    # Opaque models have no cell declarations to use as a fallback identity check.
    model.write_text("library(max) {}")
    inputs = build_scenario_inputs(workspace, step, optimization={})
    assert inputs.setup_libs == inputs.min_libs == (model, pll)


@pytest.mark.parametrize("workspace", ["v2"], indirect=True)
def test_ccs_corners_resolve_symlinked_io_and_reject_unknown_setup(workspace, step):
    root = workspace.pdk.root
    ss = root / "ICsprout55_9TSVT_ss_v1p08_125c_basic_ccs.lib"
    ff = root / "ICsprout55_9TSVT_ff_v1p32_-40c_basic_ccs.lib"
    tt_io = root / "ics55_io_tt_v1p2_v3p3_25c_nldm.lib"
    ss_io = root / "ics55_io_ss_v1p08_v2p97_125c_nldm.lib"
    ff_io = root / "ics55_io_ff_v1p32_v3p63_m40c_nldm.lib"
    for path in (ss, ff, tt_io, ss_io, ff_io):
        path.touch()
    alias = workspace.directory / "pads.lib"
    alias.symlink_to(tt_io)
    workspace.pdk.libs = [alias]
    groups = [{"corner": "MAX", "path": [str(ss)]}, {"corner": "MIN", "path": [str(ff)]}]
    workspace.config["sta"].write_text(json.dumps({"liberty": groups}))
    inputs = build_scenario_inputs(workspace, step, optimization={})
    assert (inputs.setup_libs, inputs.min_libs) == ((ss, ss_io), (ff, ff_io))
    for corner in ("MAX", "WCL"):
        groups[0] = {"corner": corner, "path": ["unknown.lib"]}
        workspace.config["sta"].write_text(json.dumps({"liberty": groups}))
        with pytest.raises(
            ValueError, match=rf"unique PlaceOpt setup SS corner.*sta.liberty {corner} path"
        ):
            build_scenario_inputs(workspace, step, optimization={})


@pytest.mark.parametrize("workspace", ["v2"], indirect=True)
@pytest.mark.parametrize(
    "route", [{}, {"route.bottom_layer": "MET3"}, {"route": {"bottom_layer": "MET3"}}]
)
def test_explicit_placement_layer_wins_over_ics55_baseline(workspace, step, route):
    baseline = tool_config(Path(ecc.__file__).parent / "configs", "routing_ecc.json", workspace.pdk)
    workspace.config["routing"].write_text(json.dumps(baseline))
    workspace.parameters.data = {
        **route,
        "step_params": {"placement": {"place.gpugr_bottom_routing_layer": "MET3"}},
    }
    placement = json.loads(write_step_config(workspace, step).read_text())
    assert placement["gpugr_bottom_routing_layer"] == "MET3"
    assert placement["gpugr_top_routing_layer"] == baseline["RT"]["-top_routing_layer"]


@pytest.mark.parametrize("workspace", ["v2"], indirect=True)
def test_explicit_empty_route_layer_clears_inherited_bound(workspace, step):
    baseline = tool_config(Path(ecc.__file__).parent / "configs", "routing_ecc.json", workspace.pdk)
    workspace.config["routing"].write_text(json.dumps(baseline))
    workspace.parameters.data = {"route.top_layer": ""}
    placement = json.loads(write_step_config(workspace, step).read_text())
    assert placement["gpugr_top_routing_layer"] == ""


@pytest.mark.parametrize(
    "data",
    [
        {
            "route.bottom_layer": "MET2",
            "step_params": {"placement": {"place.gpugr_bottom_routing_layer": "MET3"}},
        },
        {"route": {"bottom_layer": "MET2"}, "place.gpugr_bottom_routing_layer": "MET3"},
        {
            "config_overrides": {
                "routing": {"RT": {"-bottom_routing_layer": "MET2"}},
                "placeopt": {"gpugr_bottom_routing_layer": "MET3"},
            }
        },
    ],
)
def test_conflicting_explicit_routing_layers_fail_before_publication(workspace, step, data):
    workspace.parameters.data = data
    with pytest.raises(ValueError, match="Conflicting bottom routing layer overrides.*MET3.*MET2"):
        write_step_config(workspace, step)
    assert not (step.directory / "config").exists()


def test_captable_header_read_is_bounded(tmp_path, monkeypatch):
    table = tmp_path / "long.captab"
    table.write_bytes(b"#" + b"x" * (1024 * 1024) + b"\nFORMAT OPEN_CAPTAB 1.0\n")
    with table.open("rb") as stream:
        monkeypatch.setattr(Path, "open", lambda self, mode: contextlib.nullcontext(stream))
        assert not is_preroute_captable_file(table)
        assert stream.tell() == 65536


@pytest.mark.parametrize("length", [65536, 65537])
def test_captable_header_limit_counts_crlf_bytes(tmp_path, length):
    table = tmp_path / "boundary.captab"
    directive = b"\r\nFORMAT OPEN_CAPTAB 1.0"
    table.write_bytes(b"#".ljust(length - len(directive), b" ") + directive)
    assert is_preroute_captable_file(table) is (length == 65536)
