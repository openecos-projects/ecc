"""QoR V5 feasibility, prescriptions and comparison contracts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from chipcompiler.analysis.qor import (
    build_qor_analysis,
    compare_qor_analyses,
    render_qor_analysis,
    render_qor_delta,
)
from chipcompiler.analysis.qor.diagnosis import build_diagnoses
from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.feasibility import evaluate_feasibility
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.loader import load_workspace_qor_inputs
from chipcompiler.analysis.qor.models import (
    CriticalPathAnatomy,
    Feasibility,
    QorDimension,
)
from chipcompiler.analysis.qor.prescriptions import build_prescriptions, classify_setup_root_cause
from chipcompiler.analysis.qor.schema import validate_report
from chipcompiler.analysis.qor.scoring import (
    evaluate_quality_potential_summary,
    evaluate_scalar_summary,
)
from chipcompiler.data.parameter_schema import parse_cli_overrides
from chipcompiler.engine.snapshot.qor import (
    build_qor_snapshot_extension,
    validate_qor_snapshot_extension,
)
from test.analysis.qor.helpers import (
    FULL_FLOW,
    gcd_corners,
    gcd_metrics,
    make_inputs,
    make_metric,
    write_json,
)


def _assert_patch_valid_for_ecc_cli(param_patch: dict) -> None:
    """Verify every key/value in a prescription's param_patch parses cleanly via ECC CLI schema."""
    pairs = []
    for key, value in param_patch.items():
        rendered = ("true" if value else "false") if isinstance(value, bool) else str(value)
        pairs.append(f"{key}={rendered}")
    parsed, errors = parse_cli_overrides(pairs)
    assert errors == [], f"invalid param_patch {param_patch!r}: {errors}"
    assert set(parsed.keys()) == set(param_patch.keys())


class TestFeasibilityRefinementAndLecGate:
    def test_gate_lec_omitted_when_absent_or_skipped(self):
        # Absent from flow_states -> omitted
        feas = evaluate_feasibility(make_inputs(gcd_metrics(), FULL_FLOW))
        assert all(g.id != "GATE_LEC" for g in feas.gates)
        assert feas.status == "PASS"
        assert feas.verdict == "PASS"
        assert feas.failure_domain == "none"
        assert feas.closure_gap is None

        # Explicitly Skipped -> omitted
        states_skipped = {**FULL_FLOW, "post_route_lec": "Skipped"}
        feas_skip = evaluate_feasibility(make_inputs(gcd_metrics(), states_skipped))
        assert all(g.id != "GATE_LEC" for g in feas_skip.gates)
        assert feas_skip.status == "PASS"

        # Marked in skipped_steps -> omitted
        states_flag = {**FULL_FLOW, "post_route_lec": "Unstart"}
        feas_flag = evaluate_feasibility(
            make_inputs(gcd_metrics(), states_flag, skipped_steps=frozenset({"post_route_lec"}))
        )
        assert all(g.id != "GATE_LEC" for g in feas_flag.gates)

    def test_gate_lec_states_proven_failed_corrupt_not_verified(self, tmp_path):
        # Unstart -> not_verified
        states_unstart = {**FULL_FLOW, "post_route_lec": "Unstart"}
        feas = evaluate_feasibility(make_inputs(gcd_metrics(), states_unstart))
        lec = next(g for g in feas.gates if g.id == "GATE_LEC")
        assert (lec.state, lec.availability) == ("unavailable", "not_verified")
        assert feas.status == "NOT_VERIFIED"

        # Success + proven result.json on disk -> passed
        from chipcompiler.data.workspace.config import save_workspace_config
        from test.flow_fixture import step_fields

        root = tmp_path / "proven" / "ws"
        steps = [
            {"name": "drc", "tool": "ecc", "state": "Success", **step_fields("drc", "ecc")},
            {"name": "lvs", "tool": "ecc", "state": "Success", **step_fields("lvs", "ecc")},
            {"name": "sta", "tool": "ecc", "state": "Success", **step_fields("sta", "ecc")},
            {"name": "harden", "tool": "ecc", "state": "Success", **step_fields("harden", "ecc")},
            {
                "name": "post_route_lec",
                "tool": "kepler_formal",
                "state": "Success",
                **step_fields("post_route_lec", "kepler_formal"),
            },
        ]
        write_json(root / "home" / "flow.json", {"schema_version": 3, "steps": steps})
        assert save_workspace_config(root, {"design": "gcd", "frequency_max": 50.0})
        ws = SimpleNamespace(
            directory=str(root),
            name="gcd",
            design=SimpleNamespace(name="gcd"),
            flow=SimpleNamespace(data={}),
        )
        lec_dir = root / step_fields("post_route_lec", "kepler_formal")["directory"]
        from chipcompiler.data.artifacts.lec import netlist_fields

        proof = {"status": "proven"}
        for role in ("golden", "gate"):
            netlist = root / f"{role}.v"
            netlist.write_text("module gcd; endmodule")
            identity = netlist_fields(netlist)
            proof[f"{role}_verilog"] = netlist.name
            proof[f"{role}_sha256"] = identity["sha256"]
            proof[f"{role}_size_bytes"] = identity["size_bytes"]
        write_json(lec_dir / "result.json", proof)
        inputs = load_workspace_qor_inputs(ws)
        assert inputs.lec_status == "proven"
        lec_gate = next(g for g in evaluate_feasibility(inputs).gates if g.id == "GATE_LEC")
        assert lec_gate.state == "passed"
        (root / "golden.v").unlink()
        assert load_workspace_qor_inputs(ws).lec_status == "stale"

        # Success + not_equivalent / falsified / failed -> failed (PHYSICAL_FAIL)
        for bad_status in ("not_equivalent", "failed", "falsified"):
            write_json(lec_dir / "result.json", {"status": bad_status})
            bad_inputs = load_workspace_qor_inputs(ws)
            bad_feas = evaluate_feasibility(bad_inputs)
            bad_gate = next(g for g in bad_feas.gates if g.id == "GATE_LEC")
            assert bad_gate.state == "failed"
            assert bad_feas.status == "PHYSICAL_FAIL"
            assert bad_feas.verdict == "PHYSICAL_FAIL"
            assert bad_feas.failure_domain == "physical_only"

        # Success + missing/unparseable result.json -> corrupt (UNKNOWN)
        (lec_dir / "result.json").unlink()
        corrupt_inputs = load_workspace_qor_inputs(ws)
        corrupt_gate = next(
            g for g in evaluate_feasibility(corrupt_inputs).gates if g.id == "GATE_LEC"
        )
        assert (corrupt_gate.state, corrupt_gate.availability) == ("unavailable", "corrupt")

    def test_verdict_failure_domain_and_closure_gap_matrix(self):
        # Timing-only failure (tpu-like)
        m_timing = gcd_metrics()
        m_timing["sta_setup_wns"].value = -0.024
        m_timing["sta_setup_violation_count"].value = 4
        f_timing = evaluate_feasibility(make_inputs(m_timing, FULL_FLOW))
        assert f_timing.status == "PHYSICAL_FAIL"
        assert f_timing.verdict == "TIMING_FAIL"
        assert f_timing.failure_domain == "timing_only"
        assert f_timing.closure_gap == "Setup -0.024 ns (0 DRC, 0 LVS)"

        # Physical-only failure (sm4-like)
        m_phys = gcd_metrics()
        m_phys["drc_count"].value = 1
        m_phys["sta_setup_wns"].value = 0.832
        f_phys = evaluate_feasibility(make_inputs(m_phys, FULL_FLOW))
        assert f_phys.status == "PHYSICAL_FAIL"
        assert f_phys.verdict == "PHYSICAL_FAIL"
        assert f_phys.failure_domain == "physical_only"
        assert f_phys.closure_gap == "1 DRC violation (+0.832 ns setup)"

        # Physical + timing failure (can_top-like)
        m_both = gcd_metrics()
        m_both["drc_count"].value = 7589
        m_both["lvs_count"].value = 100
        m_both["sta_setup_wns"].value = -4.632
        m_both["sta_hold_wns"].value = -0.048
        f_both = evaluate_feasibility(make_inputs(m_both, FULL_FLOW))
        assert f_both.status == "PHYSICAL_FAIL"
        assert f_both.verdict == "PHYSICAL_FAIL"
        assert f_both.failure_domain == "physical_and_timing"
        assert f_both.closure_gap == "DRC 7589, LVS 100, Setup -4.632 ns, Hold -0.048 ns"

        # Artifacts-only failure
        m_art = gcd_metrics()
        m_art["harden_artifact_missing_count"].value = 2
        f_art = evaluate_feasibility(make_inputs(m_art, FULL_FLOW))
        assert f_art.status == "PHYSICAL_FAIL"
        assert f_art.verdict == "PHYSICAL_FAIL"
        assert f_art.failure_domain == "artifacts_only"
        assert f_art.closure_gap == "2 missing harden artifacts"


class TestQualityPotentialAndBandCap:
    def test_blocked_design_keeps_veto_and_publishes_quality_potential(self):
        # Near-passing timing-only failure (high quality potential)
        m_near = gcd_metrics()
        m_near["sta_setup_wns"].value = -0.024
        in_near = make_inputs(m_near, FULL_FLOW, corners=gcd_corners(), tclk_ns=10.0)
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_near):
            a_near = build_qor_analysis(None)

        # Catastrophic physical + timing failure (low quality potential)
        m_bad = gcd_metrics()
        m_bad["drc_count"].value = 5000
        m_bad["lvs_count"].value = 200
        m_bad["sta_setup_wns"].value = -4.0
        m_bad["sta_hold_wns"].value = -0.3
        m_bad["core_utilization"].value = 0.90
        m_bad["place_rudy_utilization_max"].value = 1.5
        in_bad = make_inputs(m_bad, FULL_FLOW, tclk_ns=10.0)
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_bad):
            a_bad = build_qor_analysis(None)

        assert a_near.scalar_summary.score == 0.0
        assert a_near.scalar_summary.status == "FAIL"
        assert a_near.interim_summary is None
        assert a_near.quality_potential_summary is not None
        assert a_bad.quality_potential_summary is not None
        assert a_near.quality_potential_summary.score is not None
        assert a_bad.quality_potential_summary.score is not None
        assert a_near.quality_potential_summary.score > a_bad.quality_potential_summary.score + 30.0
        assert validate_report(a_near.to_dict()) == []
        assert "QUALITY POTENTIAL" in render_qor_analysis(a_near, in_near)

    def test_refined_band_cap_for_secondary_vs_primary_dimensions(self):
        dims = {
            "timing": QorDimension("timing", 95.0, "PASS", []),
            "interconnect": QorDimension("interconnect", 95.0, "PASS", []),
            "area": QorDimension("area", 45.0, "FAIL", []),
            "power": QorDimension("power", 95.0, "PASS", []),
            "robustness": QorDimension("robustness", 90.0, "PASS", []),
        }
        # Under balanced, area is secondary -> capped to YELLOW, not ORANGE
        s_bal = evaluate_scalar_summary(Feasibility("PASS", []), dims, "balanced")
        assert s_bal.status == "YELLOW"
        # Under area_optimized, area IS primary -> capped to ORANGE
        s_area = evaluate_scalar_summary(Feasibility("PASS", []), dims, "area_optimized")
        assert s_area.status == "ORANGE"
        # Core timing < 40 still forces RED
        dims_red = dict(dims, timing=QorDimension("timing", 35.0, "FAIL", []))
        assert (
            evaluate_scalar_summary(Feasibility("PASS", []), dims_red, "balanced").status == "RED"
        )
        # Quality potential helper only runs for PHYSICAL_FAIL
        assert evaluate_quality_potential_summary(Feasibility("PASS", []), dims, "balanced") is None


class TestSevenLevelTriageAndPrescriptions:
    def test_nvp_deduplication_and_p0_to_p6_ordering(self):
        # Simultaneous DRC + Hold + TDRC + Setup + NVP failures
        metrics = gcd_metrics()
        metrics["drc_count"].value = 25
        metrics["lvs_count"].value = 5
        metrics["sta_setup_wns"].value = -1.5
        metrics["sta_setup_violation_count"].value = 80
        metrics["sta_hold_wns"].value = -0.06
        metrics["sta_hold_violation_count"].value = 12
        metrics["sta_max_transition_violation_count"].value = 30
        inputs = make_inputs(metrics, FULL_FLOW, tclk_ns=10.0)
        bundle = compute_features(inputs)
        dims = evaluate_dimensions(bundle, inputs)
        feas = evaluate_feasibility(inputs)
        diags = build_diagnoses(feas, dims, bundle, inputs)
        rxs = build_prescriptions(feas, dims, bundle, inputs)

        diag_ids = [d.diagnosis_id for d in diags]
        # Duplicate NVP diagnoses folded into parent slack gates
        assert "diag.signoff.gate_setup_nvp" not in diag_ids
        assert "diag.signoff.gate_hold_nvp" not in diag_ids
        assert "diag.signoff.gate_setup_slack" in diag_ids
        assert "diag.signoff.gate_hold_slack" in diag_ids

        # Strict non-decreasing priority_tier across both diagnoses and prescriptions
        tiers = [d.priority_tier for d in diags]
        assert tiers == sorted(tiers)
        rx_tiers = [rx.priority_tier for rx in rxs]
        assert rx_tiers == sorted(rx_tiers)
        # DRC/LVS (P1) < Hold (P2) < Setup (P4) < advisory TDRC (P5)
        assert diag_ids.index("diag.signoff.gate_drc") < diag_ids.index(
            "diag.signoff.gate_hold_slack"
        )
        assert diag_ids.index("diag.signoff.gate_hold_slack") < diag_ids.index(
            "diag.signoff.gate_setup_slack"
        )
        assert diag_ids.index("diag.signoff.gate_setup_slack") < diag_ids.index(
            "diag.signoff.gate_max_transition"
        )
        # Bottlenecks are NOT skipped even under PHYSICAL_FAIL
        assert any(d.diagnosis_id.startswith("diag.quality.") for d in diags)
        # Non-causal interpretation invariant
        for d in diags:
            assert "caused" not in d.interpretation.lower()
            assert "proves" not in d.interpretation.lower()
        # Every prescription param_patch is CLI-valid
        for rx in rxs:
            _assert_patch_valid_for_ecc_cli(rx.param_patch)

    def test_p0_mpc66_tiny_overflow_and_all_four_setup_attributions(self):
        # P0: MPC66 tiny overflow
        mpc_states = {**FULL_FLOW, "placement": "Incomplete"}
        mpc_inputs = make_inputs(
            {"synthesis_cell_count": make_metric("synthesis_cell_count", 254, step="synthesis")},
            mpc_states,
            is_mpc66=True,
        )
        mpc_bundle = compute_features(mpc_inputs)
        mpc_rxs = build_prescriptions(
            evaluate_feasibility(mpc_inputs),
            evaluate_dimensions(mpc_bundle, mpc_inputs),
            mpc_bundle,
            mpc_inputs,
        )
        assert mpc_rxs[0].priority_tier == 0
        assert mpc_rxs[0].root_cause_code == "area.mpc66_io_overhead"
        assert mpc_rxs[0].param_patch == {}
        assert not mpc_rxs[0].cli_command and mpc_rxs[0].rerun_from_step is None

        # Setup 1: caused_by_congestion
        m1 = gcd_metrics()
        m1["sta_setup_wns"].value = -0.3
        m1["drc_count"].value = 5
        key = "route_la_total_overflow"
        m1[key] = make_metric(key, 1, step="routing")
        in1 = make_inputs(m1, FULL_FLOW, tclk_ns=10.0, verified_congestion_counts=True)
        assert classify_setup_root_cause(in1, compute_features(in1)) == "setup.caused_by_congestion"

        # Setup 2: caused_by_hold_bloat (tpu-like)
        m2 = gcd_metrics()
        m2["sta_setup_wns"].value = -0.024
        m2["sta_hold_wns"].value = 0.10
        flow = {**FULL_FLOW, "timing_optimization": "Success"}
        in2 = make_inputs(m2, flow, tclk_ns=10.0, current_hold_margin=0.10)
        b2 = compute_features(in2)
        assert classify_setup_root_cause(in2, b2) == "setup.caused_by_hold_bloat"
        rxs2 = build_prescriptions(evaluate_feasibility(in2), evaluate_dimensions(b2, in2), b2, in2)
        setup_rx2 = next(r for r in rxs2 if r.root_cause_code == "setup.caused_by_hold_bloat")
        assert setup_rx2.rerun_from_step == "timing_optimization"
        assert setup_rx2.param_patch == {"timing_opt.hold_margin": 0.05}
        _assert_patch_valid_for_ecc_cli(setup_rx2.param_patch)

        # Setup 3: caused_by_drv_slew
        m3 = gcd_metrics()
        m3["sta_setup_wns"].value = -0.8
        m3["sta_max_transition_violation_count"].value = 80
        in3 = make_inputs(m3, FULL_FLOW, tclk_ns=10.0)
        assert classify_setup_root_cause(in3, compute_features(in3)) == "setup.caused_by_drv_slew"

        # Setup 4: rtl_logic_depth_bound
        m4 = gcd_metrics()
        m4["sta_setup_wns"].value = -1.2
        m4["core_utilization"].value = 0.60
        anatomy = CriticalPathAnatomy(
            analysis_type="setup",
            worst_corner="MAX_125/Cworst",
            path_id="p1",
            path_group="clk",
            start_point="r0:Q",
            end_point="r1:D",
            slack_ns=-1.2,
            arrival_ns=11.2,
            required_ns=10.0,
            logic_levels=24,
            buffer_count=5,
            cell_delay_ns=9.5,
            net_delay_ns=0.5,
            total_data_delay_ns=10.0,
            cell_delay_pct=95.0,
            net_delay_pct=5.0,
            is_io_path=False,
            bottleneck_class="logic_dominated",
        )
        in4 = make_inputs(m4, FULL_FLOW, tclk_ns=10.0, critical_path_anatomy=anatomy)
        b4 = compute_features(in4)
        assert classify_setup_root_cause(in4, b4) == "setup.rtl_logic_depth_bound"
        rxs4 = build_prescriptions(evaluate_feasibility(in4), evaluate_dimensions(b4, in4), b4, in4)
        for rx in rxs4:
            _assert_patch_valid_for_ecc_cli(rx.param_patch)

        # Setup default: timing_shortfall
        m5 = gcd_metrics()
        m5["sta_setup_wns"].value = -1.0
        in5 = make_inputs(m5, FULL_FLOW, tclk_ns=10.0)
        b5 = compute_features(in5)
        assert classify_setup_root_cause(in5, b5) == "setup.timing_shortfall"
        rxs5 = build_prescriptions(evaluate_feasibility(in5), evaluate_dimensions(b5, in5), b5, in5)
        for rx in rxs5:
            _assert_patch_valid_for_ecc_cli(rx.param_patch)


class TestQorDeltaAndCliCompare:
    def test_compare_qor_analyses_verdicts_and_renderer(self):
        m_base = gcd_metrics()
        m_base["drc_count"].value = 10
        m_base["sta_setup_wns"].value = -0.5
        m_base["die_area"] = make_metric("die_area", 10000.0, step="post_floorplan")
        in_base = make_inputs(
            m_base, FULL_FLOW, tclk_ns=10.0, power_total_uw=1000.0, workspace_path="/ws/base"
        )
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_base):
            a_base = build_qor_analysis(None)

        m_curr = gcd_metrics()
        m_curr["drc_count"].value = 0
        m_curr["sta_setup_wns"].value = 0.4
        m_curr["die_area"] = make_metric("die_area", 9500.0, step="post_floorplan")
        in_curr = make_inputs(
            m_curr, FULL_FLOW, tclk_ns=10.0, power_total_uw=900.0, workspace_path="/ws/curr"
        )
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_curr):
            a_curr = build_qor_analysis(None)

        delta_imp = compare_qor_analyses(a_curr, a_base, in_curr, in_base)
        assert delta_imp.verdict == "improved"
        assert delta_imp.metrics["drc_count"]["delta"] == pytest.approx(-10.0)
        assert delta_imp.metrics["die_area_um2"]["delta_pct"] == pytest.approx(-5.0)
        assert delta_imp.metrics["power_uw"]["delta_pct"] == pytest.approx(-10.0)
        text = render_qor_delta(delta_imp)
        assert "QoR DELTA COMPARISON - Verdict: IMPROVED" in text
        assert "[IMPROVEMENTS]" in text

        delta_reg = compare_qor_analyses(a_base, a_curr, in_base, in_curr)
        assert delta_reg.verdict == "regressed"

        delta_same = compare_qor_analyses(a_curr, a_curr, in_curr, in_curr)
        assert delta_same.verdict == "unchanged"

        # Mixed: setup improved, area regressed
        m_mix = gcd_metrics()
        m_mix["sta_setup_wns"].value = 0.8
        m_mix["die_area"] = make_metric("die_area", 12000.0, step="post_floorplan")
        in_mix = make_inputs(
            m_mix, FULL_FLOW, tclk_ns=10.0, power_total_uw=900.0, workspace_path="/ws/mix"
        )
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_mix):
            a_mix = build_qor_analysis(None)
        delta_mix = compare_qor_analyses(a_mix, a_curr, in_mix, in_curr)
        assert delta_mix.verdict == "mixed"

    def test_cli_report_qor_compare_flag(self, tmp_path, capsys, monkeypatch):
        from chipcompiler.cli import main as cli_main

        project_dir = tmp_path / "proj"
        project_dir.mkdir()
        base_dir = project_dir / "ws_base"
        curr_dir = project_dir / "default"
        base_dir.mkdir(parents=True, exist_ok=True)
        curr_dir.mkdir(parents=True, exist_ok=True)
        write_json(
            project_dir / "project.json",
            {
                "schema_version": 1,
                "project_id": "proj_test",
                "name": "test_proj",
                "design_name": "gcd",
                "root_path": str(project_dir),
                "workspaces": [
                    {
                        "workspace_id": "ws_base",
                        "name": "ws_base",
                        "workspace_path": str(base_dir),
                    },
                    {
                        "workspace_id": "default",
                        "name": "default",
                        "workspace_path": str(curr_dir),
                    },
                ],
            },
        )

        m_base = gcd_metrics()
        m_base["sta_setup_wns"].value = -0.2
        in_base = make_inputs(m_base, FULL_FLOW, tclk_ns=10.0, workspace_path=str(base_dir))
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_base):
            a_base = build_qor_analysis(None)

        m_curr = gcd_metrics()
        m_curr["sta_setup_wns"].value = 0.5
        in_curr = make_inputs(m_curr, FULL_FLOW, tclk_ns=10.0, workspace_path=str(curr_dir))
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: in_curr):
            a_curr = build_qor_analysis(None)

        ws_map = {
            str(base_dir): SimpleNamespace(
                directory=str(base_dir), name="base", design=SimpleNamespace(name="gcd")
            ),
            str(curr_dir): SimpleNamespace(
                directory=str(curr_dir), name="curr", design=SimpleNamespace(name="gcd")
            ),
        }
        report_map = {str(base_dir): a_base, str(curr_dir): a_curr}
        inputs_map = {str(base_dir): in_base, str(curr_dir): in_curr}

        monkeypatch.setattr(
            "chipcompiler.storage.workspace.load_workspace",
            lambda path, **_kw: ws_map[os.path.abspath(str(path))],
        )
        from chipcompiler.analysis.qor import loader as loader_mod
        from chipcompiler.analysis.qor import report as report_mod

        monkeypatch.setattr(report_mod, "build_qor_report", lambda ws: report_map[ws.directory])
        monkeypatch.setattr(
            report_mod,
            "generate_qor_report",
            lambda ws, report=None: render_qor_analysis(
                report or report_map[ws.directory], inputs_map[ws.directory]
            ),
        )
        monkeypatch.setattr(
            loader_mod, "load_workspace_qor_inputs", lambda ws: inputs_map[ws.directory]
        )
        monkeypatch.setattr("chipcompiler.analysis.qor.write_qor_report", lambda ws, a=None: None)

        rc = cli_main.run(
            [
                "report",
                "qor",
                "--project",
                str(project_dir),
                "--workspace",
                "default",
                "--compare",
                "ws_base",
                "--json",
            ]
        )
        assert rc == 0
        records = json.loads(capsys.readouterr().out)
        assert records[0]["compare_verdict"] == "improved"
        assert records[0]["delta"]["verdict"] == "improved"
        written = Path(records[0]["path"]).read_text()
        assert "QoR DELTA COMPARISON" in written
        assert "TIMING_FAIL -> PASS" in written
        assert "Closure Gap" in written and "Setup -0.200 ns" in written
        assert records[0]["delta"]["feasibility_before"] == "TIMING_FAIL"
        assert records[0]["baseline_gate_status"] == "TIMING_FAIL"
        assert "Setup -0.200 ns" in records[0]["baseline_closure_gap"]
        assert "FEASIBILITY STATUS : TIMING_FAIL" in render_qor_analysis(a_base, in_base)
        markdown = tmp_path / "comparison.md"
        assert (
            cli_main.run(
                [
                    "report",
                    "qor",
                    "--project",
                    str(project_dir),
                    "--workspace",
                    "default",
                    "--compare",
                    "ws_base",
                    "-o",
                    str(markdown),
                ]
            )
            == 0
        )
        header = markdown.read_text().split("```")[0]
        assert "| Baseline | TIMING_FAIL | Setup -0.200 ns" in header
        assert "| Current | PASS |" in header

    def test_snapshot_extension_and_schema_reject_invalid_v5_fields(self):
        inputs = make_inputs(gcd_metrics(), FULL_FLOW, corners=gcd_corners(), tclk_ns=10.0)
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: inputs):
            analysis = build_qor_analysis(None)
        payload = analysis.to_dict()
        assert validate_report(payload) == []
        ext = build_qor_snapshot_extension(analysis, [])
        assert validate_qor_snapshot_extension(ext) is True

        # Reject invalid V5 additive fields
        bad_verdict = dict(payload, feasibility={**payload["feasibility"], "verdict": "BOGUS"})
        assert any("verdict" in err for err in validate_report(bad_verdict))
        bad_domain = dict(
            payload, feasibility={**payload["feasibility"], "failure_domain": "unknown_dom"}
        )
        assert any("failure_domain" in err for err in validate_report(bad_domain))
        bad_band = dict(payload, power={**payload["power"], "advisory_band": "EXTREME"})
        assert any("advisory_band" in err for err in validate_report(bad_band))
