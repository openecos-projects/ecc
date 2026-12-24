"""QoR V5 priors, physical evidence, power, trajectory and early warnings."""

import json
import os
from unittest import mock

import pytest

from chipcompiler.analysis.qor import (
    build_qor_analysis,
    render_qor_analysis,
)
from chipcompiler.analysis.qor.artifacts import EmirFacts, LayoutRouteFacts
from chipcompiler.analysis.qor.calibration import apply_priors_to_calibration, resolve_calibration
from chipcompiler.analysis.qor.diagnosis import build_diagnoses
from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.emir import read_emir_facts
from chipcompiler.analysis.qor.feasibility import evaluate_feasibility
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.models import (
    Feasibility,
)
from chipcompiler.analysis.qor.priors import (
    PriorsOverlay,
    load_priors_overlay,
    normalize_pdk_major,
)
from chipcompiler.analysis.qor.schema import validate_report
from chipcompiler.analysis.qor.trajectory import (
    evaluate_pre_route_early_warning,
    extract_critical_path_anatomy,
    extract_stage_trajectory,
)
from chipcompiler.data.step import StepDirectories
from test.analysis.qor.helpers import (
    FULL_FLOW,
    gcd_metrics,
    loader_metric,
    make_inputs,
    make_metric,
    write_json,
    write_step_payload,
)


class TestPriorsCalibrationEmirAndCongestion:
    def test_pdk_major_normalization_and_priors_loading(self, tmp_path):
        assert normalize_pdk_major("ics55-v2") == "2"
        assert normalize_pdk_major("v2.0.0") == "2"
        assert normalize_pdk_major("v2-2026.10.28-525ac37") == "2"
        assert normalize_pdk_major("3.1.4") == "3"

        priors_file = tmp_path / "agent_priors.json"
        payload = {
            "schema_version": 1,
            "release_id": "r1-test",
            "fingerprint": {
                "ecc_version": "0.1.0a12",
                "build_commit": None,
                "pdk_id": "ics55",
                "pdk_version": "ics55-v2",
            },
            "inflation_model": {
                "base_growth_factor": 1.18,
                "watch_std_ut": 0.84,
                "cliff_std_ut": 0.88,
                "mpc66_tiny": {
                    "max_cells": 2000,
                    "io_buffer_cell_equivalent": 765,
                    "max_recommended_core_util": 0.25,
                },
            },
            "pre_route_prune_gates": {
                "std_ut_guard": 0.91,
                "congestion_limit": 0.35,
                "setup_wns_period_ratio_guard": -0.25,
            },
            "knob_sensitivities": {"timing_opt.hold_margin": {"baseline_value": 0.1}},
        }
        priors_file.write_text(json.dumps(payload))

        exact = load_priors_overlay(
            {"qor_agent_priors_path": str(priors_file)},
            pdk_id="ics55",
            pdk_version="v2.0.0",
            current_ecc_version="0.1.0-alpha.12",
            current_build_commit=None,
        )
        assert exact.active is True
        assert exact.match_level == "exact"
        assert exact.release_id == "r1-test"
        assert exact.cliff_std_ut == pytest.approx(0.88)

        # Calibration override from active priors
        preset_name, cfg, warn = resolve_calibration("ics55_9t")
        assert preset_name == "ics55_9t" and warn is None
        tuned = apply_priors_to_calibration(cfg, exact)
        assert tuned.tau_area_hard_max == pytest.approx(0.88)
        assert tuned.tau_area_growth_pref == pytest.approx(1.18)

        # Mismatched PDK -> inactive, builtin fallback
        mismatched = load_priors_overlay(
            {"qor_agent_priors_path": str(priors_file)},
            pdk_id="sg13g2",
            pdk_version="v1.0.0",
        )
        assert mismatched.active is False
        assert mismatched.match_level == "mismatched"

        # Env var fallback
        with mock.patch.dict(os.environ, {"ECC_AGENT_PRIORS_PATH": str(priors_file)}):
            via_env = load_priors_overlay(
                {},
                pdk_id="ics55",
                pdk_version="v2-2026.10.28",
                current_ecc_version="0.2.0",
            )
            assert via_env.active is True
            assert via_env.match_level == "compatible"

    def test_hold_guardband_0_03_eliminates_false_hold_margin_thin(self):
        inputs = make_inputs(
            {
                **gcd_metrics(),
                "sta_hold_wns": make_metric("sta_hold_wns", 0.045),
            },
            FULL_FLOW,
            tclk_ns=10.0,
        )
        bundle = compute_features(inputs)
        dims = evaluate_dimensions(bundle, inputs)
        feas = evaluate_feasibility(inputs)
        diags = build_diagnoses(feas, dims, bundle, inputs)
        assert all(d.diagnosis_id != "diag.sta.hold_margin_thin" for d in diags)

    def test_scale_aware_area_for_tiny_design_and_mpc66(self):
        # Tiny clean design (< 1000 cells, 1.41x growth)
        tiny = make_inputs(
            {"synthesis_cell_count": make_metric("synthesis_cell_count", 271, step="synthesis")},
            FULL_FLOW,
        )
        tiny.layout_route = LayoutRouteFacts(
            prefiller_std_cell_area=705.0,
            macro_area=0.0,
            core_area=1000.0,
            init_std_cell_area=500.0,
        )
        dims_tiny = evaluate_dimensions(compute_features(tiny), tiny)
        assert dims_tiny["area"].value > 90.0
        assert dims_tiny["area"].state == "PASS"

        # Tiny MPC66 design with low core_util=0.18 -> relaxed tau_area_min=0.12 gives 100.0
        mpc = make_inputs(
            {
                "synthesis_cell_count": make_metric("synthesis_cell_count", 254, step="synthesis"),
                "core_utilization": make_metric("core_utilization", 0.18, step="post_floorplan"),
            },
            FULL_FLOW,
            is_mpc66=True,
        )
        dims_mpc = evaluate_dimensions(compute_features(mpc), mpc)
        assert dims_mpc["area"].value == pytest.approx(100.0)

    def test_synthetic_emir_excluded_from_robustness_score_but_kept_as_advisory(self, tmp_path):
        root = tmp_path / "ws"
        root.mkdir()
        dirs = StepDirectories.from_records(root, [])
        emir_dir = dirs.path("emir")
        report_dir = emir_dir / "report"
        report_dir.mkdir(parents=True)
        (report_dir / "ir.rpt").write_text("Voltage Ideal Net XY Layer\n1.199 1.2 VDD (0,0) M1\n")
        write_json(
            emir_dir / "feature" / "emir.step.json",
            {"emir": {"technology_is_synthetic": True}},
        )
        facts = read_emir_facts(root, dirs, {"emir": "Success"})
        assert facts is not None and facts.is_synthetic is True

        # With synthetic EMIR (ir_drop ~0.08%, normally 100 pts), Q_R must NOT be boosted
        base = make_inputs(
            {
                "clock_path_min_buffer": make_metric("clock_path_min_buffer", 1, step="cts"),
                "clock_path_max_buffer": make_metric("clock_path_max_buffer", 5, step="cts"),
            },
            FULL_FLOW,
            tclk_ns=10.0,
        )
        qr_no_emir = evaluate_dimensions(compute_features(base), base)["robustness"].value
        base.emir = EmirFacts(max_ir_drop_pct=0.0001, is_synthetic=True)
        bundle_syn = compute_features(base)
        dim_syn = evaluate_dimensions(bundle_syn, base)["robustness"]
        assert dim_syn.value == pytest.approx(qr_no_emir)
        ir_feat = next(f for f in dim_syn.features if f.feature_id == "F_EMIR_IR_DROP_PCT")
        assert ir_feat.value == pytest.approx(0.0001)
        for exploratory, coverage in ((True, 100), (False, 72.73), (False, 95)):
            write_json(
                emir_dir / "feature" / "emir.step.json",
                {
                    "emir": {
                        "exploratory": exploratory,
                        "supply_coverage": {"coverage_percent": coverage},
                    }
                },
            )
            base.emir = read_emir_facts(root, dirs, {"emir": "Success"})
            score = evaluate_dimensions(compute_features(base), base)["robustness"].value
            if coverage == 95:
                assert score is not None and qr_no_emir is not None and score > qr_no_emir
            else:
                assert score == pytest.approx(qr_no_emir)

    def test_clean_post_route_without_la_does_not_trigger_false_place_congestion(self):
        inputs = make_inputs(
            {
                "place_hpwl": make_metric("place_hpwl", 1000.0, step="placement"),
                "place_grwl": make_metric("place_grwl", 1100.0, step="placement"),
                "place_rudy_utilization_max": make_metric(
                    "place_rudy_utilization_max", 0.9, step="placement"
                ),
                "route_wirelength": make_metric("route_wirelength", 1200.0, step="routing"),
                "route_dr_total_violation_count": make_metric(
                    "route_dr_total_violation_count", 0, step="routing"
                ),
            },
            FULL_FLOW,
            tclk_ns=10.0,
        )
        bundle = compute_features(inputs)
        assert bundle.post_route is True
        assert bundle.congestion_severity is not None
        assert bundle.congestion_severity <= 0.15
        diags = build_diagnoses(
            Feasibility("PASS", []), evaluate_dimensions(bundle, inputs), bundle, inputs
        )
        assert all(d.diagnosis_id != "diag.place.congestion" for d in diags)


class TestNormalizedPowerAdvisory:
    @pytest.mark.parametrize(
        ("total_uw", "expected_band"),
        [
            (500.0, "LOW"),  # 500 / (100 * 5) = 1.0
            (1000.0, "TYPICAL"),  # 2.0
            (1750.0, "ELEVATED"),  # 3.5
            (3000.0, "HIGH"),  # 6.0
        ],
    )
    def test_normalized_power_advisory_keeps_qp_unknown(self, total_uw, expected_band):
        inputs = make_inputs(
            {
                **gcd_metrics(),
                "synthesis_cell_count": make_metric("synthesis_cell_count", 5000, step="synthesis"),
            },
            FULL_FLOW,
            tclk_ns=10.0,
            power_total_uw=total_uw,
            power_source_kind="signoff",
        )
        with mock.patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", lambda _w: inputs):
            analysis = build_qor_analysis(None)
        assert analysis.qor_record["power"].value is None
        assert analysis.qor_record["power"].state == "UNKNOWN"
        assert analysis.power.normalized_uw_per_mhz_kgate == pytest.approx(total_uw / 500.0)
        assert analysis.power.advisory_band == expected_band
        assert analysis.power.reference_kind == "pdk_normalized"
        assert f"[{expected_band}]" in render_qor_analysis(analysis, inputs)
        assert validate_report(analysis.to_dict()) == []


class TestTrajectoryAnatomyAndEarlyWarning:
    def test_critical_path_anatomy_classifications(self, tmp_path):
        root = tmp_path / "ws"
        root.mkdir()
        dirs = StepDirectories.from_records(root, [])
        tp_path = dirs.path("sta") / "feature" / "MAX_125" / "Cworst" / "timing_paths.json"

        def _make_stages(n_cell: int, cell_d: float, net_d: float, s0_arr: float = 0.2):
            stages = [
                {
                    "kind": "point",
                    "pin": "p0",
                    "instance": "u0",
                    "cell": "DFF",
                    "transition": "rise",
                    "incremental_delay_ns": 0.0,
                    "arrival_ns": s0_arr,
                }
            ]
            for i in range(n_cell):
                stages.append(
                    {
                        "kind": "cell_arc",
                        "pin": f"u{i}:Y",
                        "instance": f"u{i}",
                        "cell": "BUFX4_9TSVT" if i % 3 == 0 else "NAND2X1_9TSVT",
                        "transition": "rise",
                        "incremental_delay_ns": cell_d,
                        "arrival_ns": s0_arr + (i + 1) * (cell_d + net_d),
                    }
                )
                stages.append(
                    {
                        "kind": "net_arc",
                        "pin": f"u{i + 1}:A",
                        "instance": f"u{i + 1}",
                        "cell": "NAND2X1_9TSVT",
                        "transition": "rise",
                        "incremental_delay_ns": net_d,
                        "arrival_ns": s0_arr + (i + 1) * (cell_d + net_d),
                    }
                )
            return stages

        # 1. logic_dominated
        write_json(
            tp_path,
            {
                "schema_version": 1,
                "corner": "MAX_125/Cworst",
                "path_limit": 10,
                "paths": [
                    {
                        "path_id": "p_logic",
                        "analysis_type": "setup",
                        "path_group": "clk",
                        "start_point": "r0:Q",
                        "end_point": "r1:D",
                        "launch_clock": "clk",
                        "capture_clock": "clk",
                        "check_type": "setup",
                        "slack_ns": -0.5,
                        "arrival_ns": 10.5,
                        "required_ns": 10.0,
                        "cppr_ns": 0.0,
                        "launch_clock_network_delay_ns": 0.2,
                        "capture_clock_network_delay_ns": 0.2,
                        "stages": _make_stages(12, 0.7, 0.1),
                    }
                ],
            },
        )
        a_logic = extract_critical_path_anatomy(None, dirs, {"sta": "Success"}, tclk_ns=10.0)
        assert a_logic is not None
        assert a_logic.bottleneck_class == "logic_dominated"
        assert a_logic.logic_levels == 12
        assert a_logic.buffer_count == 4
        assert a_logic.is_io_path is False

        assert (a_logic.cell_delay_pct, a_logic.net_delay_pct) == (87.5, 12.5)
        payload = json.loads(tp_path.read_text())
        setup = payload["paths"][0]
        hold = dict(setup, analysis_type="hold", check_type="hold", slack_ns=-0.023, path_id="h")
        for slack, expected in ((-0.01, "setup"), (0.402, "hold"), (0.0, "hold")):
            setup["slack_ns"] = slack
            payload["paths"] = [hold, setup, dict(hold, slack_ns=-0.01, path_id="h2")]
            write_json(tp_path, payload)
            path = extract_critical_path_anatomy(None, dirs, {"sta": "Success"})
            assert path and path.analysis_type == expected
            assert path.slack_ns == (slack if expected == "setup" else -0.023)

        payload["paths"] = [hold]
        write_json(tp_path, payload)
        path = extract_critical_path_anatomy(None, dirs, {"sta": "Success"})
        assert path and path.analysis_type == "hold" and path.path_id == "h"

        # 2. interconnect_dominated
        write_json(
            tp_path,
            {
                "schema_version": 1,
                "corner": "MAX_125/Cworst",
                "path_limit": 10,
                "paths": [
                    {
                        "path_id": "p_net",
                        "analysis_type": "setup",
                        "path_group": "clk",
                        "start_point": "r0:Q",
                        "end_point": "r1:D",
                        "launch_clock": "clk",
                        "capture_clock": "clk",
                        "check_type": "setup",
                        "slack_ns": -0.4,
                        "arrival_ns": 10.4,
                        "required_ns": 10.0,
                        "cppr_ns": 0.0,
                        "launch_clock_network_delay_ns": 0.2,
                        "capture_clock_network_delay_ns": 0.2,
                        "stages": _make_stages(6, 0.2, 0.3),
                    }
                ],
            },
        )
        a_net = extract_critical_path_anatomy(None, dirs, {"sta": "Success"}, tclk_ns=10.0)
        assert a_net is not None and a_net.bottleneck_class == "interconnect_dominated"

        # 3. io_constrained
        write_json(
            tp_path,
            {
                "schema_version": 1,
                "corner": "MAX_125/Cworst",
                "path_limit": 10,
                "paths": [
                    {
                        "path_id": "p_io",
                        "analysis_type": "setup",
                        "path_group": "clk",
                        "start_point": "in_port",
                        "end_point": "r1:D",
                        "launch_clock": "clk",
                        "capture_clock": "clk",
                        "check_type": "setup",
                        "slack_ns": -1.5,
                        "arrival_ns": 11.5,
                        "required_ns": 10.0,
                        "cppr_ns": 0.0,
                        "launch_clock_network_delay_ns": 0.0,
                        "capture_clock_network_delay_ns": 0.3,
                        "stages": _make_stages(10, 0.5, 0.05, s0_arr=6.0),
                    }
                ],
            },
        )
        a_io = extract_critical_path_anatomy(None, dirs, {"sta": "Success"}, tclk_ns=10.0)
        assert a_io is not None and a_io.is_io_path is True
        assert a_io.bottleneck_class == "io_constrained"

    def test_stage_trajectory_ignores_filler_inflation_and_tracks_sharpest_jump(self, tmp_path):
        root = tmp_path / "ws"
        root.mkdir()
        dirs = StepDirectories.from_records(root, [])
        flow = {
            s: "Success"
            for s in ("synthesis", "post_floorplan", "placement", "cts", "routing", "filler", "sta")
        }
        write_step_payload(
            root, dirs.name("synthesis"), [loader_metric("synthesis_cell_count", 1000)]
        )
        write_step_payload(
            root,
            dirs.name("post_floorplan"),
            [
                loader_metric("std_cell_count", 1050),
                loader_metric("effective_std_cell_utilization", 0.55),
            ],
        )
        write_step_payload(
            root,
            dirs.name("placement"),
            [
                loader_metric("std_cell_count", 1100),
                loader_metric("effective_std_cell_utilization", 0.58),
            ],
        )
        write_step_payload(
            root,
            dirs.name("cts"),
            [
                loader_metric("std_cell_count", 1300),
                loader_metric("effective_std_cell_utilization", 0.68),
            ],
        )
        write_step_payload(
            root,
            dirs.name("routing"),
            [
                loader_metric("std_cell_count", 1320),
                loader_metric("effective_std_cell_utilization", 0.69),
            ],
        )
        write_step_payload(
            root,
            dirs.name("filler"),
            [
                loader_metric("std_cell_count", 3500),
                loader_metric("effective_std_cell_utilization", 0.69),
            ],
        )
        write_step_payload(
            root,
            dirs.name("sta"),
            [
                loader_metric("std_cell_count", 3500),
                loader_metric("sta_setup_wns", 0.25),
                loader_metric("sta_hold_wns", 0.05),
            ],
        )
        traj = extract_stage_trajectory(root, dirs, flow)
        assert traj is not None
        assert traj.final_cell_growth == pytest.approx(1.32)
        assert traj.sharpest_growth_step == "cts"
        assert traj.sharpest_growth_delta == pytest.approx(0.20)

    def test_pre_route_warning_remains_advisory_with_multiple_risks(self):
        priors = PriorsOverlay()

        # Clean -> NONE
        in_ok = make_inputs(
            {
                "effective_std_cell_utilization": make_metric(
                    "effective_std_cell_utilization", 0.65, step="placement"
                )
            },
            flow_states={"placement": "Success", "routing": "Unstart"},
            tclk_ns=10.0,
        )
        ew_ok = evaluate_pre_route_early_warning(in_ok, compute_features(in_ok), priors)
        assert (ew_ok.triggered, ew_ok.severity) == (False, "NONE")

        # Watch zone -> WATCH
        in_watch = make_inputs(
            {
                "effective_std_cell_utilization": make_metric(
                    "effective_std_cell_utilization", 0.86, step="placement"
                )
            },
            flow_states={"placement": "Success", "routing": "Unstart"},
            tclk_ns=10.0,
        )
        ew_watch = evaluate_pre_route_early_warning(in_watch, compute_features(in_watch), priors)
        assert (ew_watch.triggered, ew_watch.severity) == (True, "WATCH")

        # Severe setup and density still require post-route measurements.
        at_risk = make_inputs(
            {
                "effective_std_cell_utilization": make_metric(
                    "effective_std_cell_utilization", 0.93, step="placement"
                ),
                "sta_setup_wns": make_metric("sta_setup_wns", -3.0),
            },
            flow_states={"placement": "Success", "routing": "Unstart"},
            tclk_ns=10.0,
        )
        advisory = evaluate_pre_route_early_warning(at_risk, compute_features(at_risk), priors)
        assert (advisory.triggered, advisory.severity) == (True, "WATCH")
        assert not advisory.automatic_stop and advisory.rerun_from_step is None
        assert len(advisory.reasons) == 2
