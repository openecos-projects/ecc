from math import log1p
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.analysis.qor import build_qor_analysis, render_qor_analysis
from chipcompiler.analysis.qor.artifacts import ClockSkewFacts, EmirFacts, LayoutRouteFacts
from chipcompiler.analysis.qor.diagnosis import build_diagnoses
from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.feasibility import evaluate_feasibility
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.loader import load_workspace_qor_inputs
from chipcompiler.analysis.qor.models import Feasibility, QorDimension
from chipcompiler.analysis.qor.renderer import _robustness_note
from chipcompiler.analysis.qor.schema import validate_report
from chipcompiler.analysis.qor.scoring import evaluate_interim_summary, evaluate_scalar_summary
from chipcompiler.data import StepEnum, StepMetrics, Workspace
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.engine.snapshot.qor import (
    build_qor_snapshot_extension,
    validate_qor_snapshot_extension,
)
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.metrics import build_qor_metrics_payload
from test.analysis.qor.helpers import make_inputs, make_loader_workspace, make_metric, write_json


def _inputs(**metrics):
    return make_inputs({k: make_metric(k, v) for k, v in metrics.items()}, tclk_ns=10)


def test_routed_quality_distinguishes_resolved_hotspots_and_final_violations():
    inputs = _inputs(
        place_hpwl=100,
        place_grwl=180,
        route_wirelength=400,
        route_via_count=100,
        place_rudy_utilization_max=2,
        route_la_total_overflow=0,
        route_dr_total_violation_count=0,
    )
    inputs.layout_route = LayoutRouteFacts(route_signal_wirelength=120, route_pin_count=50)
    bundle = compute_features(inputs)
    assert bundle.i_total is None
    assert (
        bundle.i_signal,
        bundle.via_per_pin,
        bundle.place_congestion_severity,
        bundle.congestion_severity,
    ) == (1.2, 2, 1, 0.15)
    dimensions = evaluate_dimensions(bundle, inputs)
    assert dimensions["interconnect"].value == pytest.approx(95.5)
    feasible = Feasibility("NOT_VERIFIED", [])
    ids = {d.diagnosis_id for d in build_diagnoses(feasible, dimensions, bundle, inputs)}
    assert "diag.place.congestion" not in ids
    inputs.metrics["route_dr_total_violation_count"].value = 1
    bundle = compute_features(inputs)
    dimensions = evaluate_dimensions(bundle, inputs)
    assert dimensions["interconnect"].value == pytest.approx(85 * (1 - 0.20 - 0.15 * log1p(1)))
    route = next(
        d
        for d in build_diagnoses(feasible, dimensions, bundle, inputs)
        if d.diagnosis_id == "diag.route.congestion"
    )
    (intervention,) = route.interventions
    assert intervention.tier == "TIER_2_BOTTLENECK"
    assert intervention.parameter_knob == "place.route_area_adjust_stop_ratio"
    assert intervention.confidence == route.intervention_confidence == "MEDIUM"
    assert intervention.validation_procedure == route.validation_required
    assert {m.name: m.value for m in route.supporting_metrics} == {
        "route_la_total_overflow": 0,
        "route_dr_total_violation_count": 1,
    }


def test_drv_penalty_distinguishes_missing_counts_from_zero():
    missing = compute_features(_inputs()).features["F_STA_DRV_PENALTY"]
    assert missing.value is None
    assert missing.state == "UNKNOWN"

    measured = compute_features(_inputs(sta_max_fanout_violation_count=0))
    penalty = measured.features["F_STA_DRV_PENALTY"]
    assert penalty.value == 0.0
    assert penalty.state == "PASS"


@pytest.mark.parametrize("tclk_ns", [2, 10, None])
def test_hold_gate_severity_uses_period_independent_scale(tclk_ns):
    inputs = _inputs(sta_hold_wns=-0.1)
    inputs.tclk_ns = tclk_ns
    bundle = compute_features(inputs)
    diagnoses = build_diagnoses(
        evaluate_feasibility(inputs), evaluate_dimensions(bundle, inputs), bundle, inputs
    )
    hold = next(d for d in diagnoses if d.diagnosis_id == "diag.signoff.gate_hold_slack")
    assert hold.severity == pytest.approx(0.80 + 0.20 * (0.1 / inputs.calibration.hold_fail_ns))


def test_timing_violation_uses_tns_hold_and_net_normalized_drv():
    inputs = _inputs(
        sta_setup_wns=-1, sta_setup_tns=-10, sta_hold_wns=-0.02, sta_max_fanout_violation_count=5
    )
    inputs.layout_route = LayoutRouteFacts(route_net_count=1000)
    bundle = compute_features(inputs)
    q_setup = 50 * (0.7 * 0.5 + 0.3 / (1 + log1p(1)))
    p_drv = 0.04 * log1p(5) + 0.5 * 5 / 1000
    assert bundle.drv_penalty == pytest.approx(p_drv)
    assert evaluate_dimensions(bundle, inputs)["timing"].value == pytest.approx(
        min(45, q_setup) * (1 - p_drv)
    )
    inputs.metrics["sta_setup_wns"].value = 2
    inputs.sta_setup_only = True
    assert evaluate_dimensions(compute_features(inputs), inputs)["timing"].value == pytest.approx(
        100 * (1 - p_drv)
    )


def test_robustness_uses_skew_and_emir_with_independent_weights():
    inputs = _inputs(clock_path_min_buffer=1, clock_path_max_buffer=2)
    assert evaluate_dimensions(compute_features(inputs), inputs)["robustness"].value == 100
    inputs.clock_skew = ClockSkewFacts(0.6, "cts")
    inputs.emir = EmirFacts(max_ir_drop_pct=0.06, em_violations=3)
    bundle = compute_features(inputs)
    q_cts = 100 * (0.12 - 0.06) / (0.12 - 0.05)
    q_ir = 50 * (1 - 0.15 * log1p(3))
    assert bundle.clock_skew_ratio == pytest.approx(0.06)
    assert evaluate_dimensions(bundle, inputs)["robustness"].value == pytest.approx(
        (0.3 * q_cts + 0.25 * q_ir) / 0.55
    )


@pytest.mark.parametrize(
    "qualification",
    [{}, {"is_synthetic": True}, {"exploratory": True}, {"supply_power_coverage": 0.94}],
)
def test_worst_rail_drives_one_qualified_penalty(tmp_path, qualification):
    from dataclasses import replace

    from chipcompiler.analysis.qor.emir import read_emir_report

    (tmp_path / "ir.rpt").write_text("0.98 1 VDD pin\n0.07 0 VSS pin\n")
    inputs = _inputs(clock_path_min_buffer=1, clock_path_max_buffer=2)
    inputs.emir = replace(read_emir_report(tmp_path, tmp_path), **qualification)
    bundle = compute_features(inputs)
    assert (
        bundle.emir_vdd_worst_drop_pct,
        bundle.emir_vss_worst_bounce_pct,
        bundle.emir_ir_drop_pct,
    ) == (0.02, 0.07, 0.07)
    dimensions = evaluate_dimensions(bundle, inputs)
    robustness = dimensions["robustness"]
    diagnoses = build_diagnoses(Feasibility("NOT_VERIFIED", []), dimensions, bundle, inputs)
    messages = [
        d.interpretation for d in diagnoses if d.diagnosis_id == "diag.emir.ir_drop_elevated"
    ]
    if qualification:
        assert robustness.value == 100
        assert not messages
        note = _robustness_note(SimpleNamespace(qor_record=dimensions), inputs)
        assert note.count("(advisory only)") == 3
        assert all(
            "Advisory" in f.interpretation
            for f in robustness.features
            if f.feature_id.startswith("F_EMIR_") and f.value is not None
        )
    else:
        assert messages == ["VSS ground bounce exceeds 5%."]
        cfg = inputs.calibration
        ir = 100 * (cfg.tau_ir_drop_fail - 0.07) / (cfg.tau_ir_drop_fail - cfg.tau_ir_drop_pref)
        assert robustness.value == pytest.approx((0.30 * 100 + 0.25 * ir) / 0.55)


def test_emir_rail_specific_metrics_exposed_as_features():
    """VDD drop and VSS bounce are exposed as separate QOR features."""
    inputs = _inputs(clock_path_min_buffer=1, clock_path_max_buffer=2)
    inputs.emir = EmirFacts(
        max_ir_drop_pct=0.08,
        vdd_worst_drop_pct=0.03,
        vss_worst_bounce_pct=0.08,
        em_violations=0,
    )
    bundle = compute_features(inputs)
    assert bundle.emir_ir_drop_pct == pytest.approx(0.08)
    assert bundle.emir_vdd_worst_drop_pct == pytest.approx(0.03)
    assert bundle.emir_vss_worst_bounce_pct == pytest.approx(0.08)
    assert bundle.emir_em_violations == 0
    feature_ids = {f.feature_id for f in bundle.features.values()}
    assert "F_EMIR_VDD_WORST_DROP_PCT" in feature_ids
    assert "F_EMIR_VSS_WORST_BOUNCE_PCT" in feature_ids
    assert "F_EMIR_IR_DROP_PCT" in feature_ids


def test_emir_rail_split_reaches_metrics_and_rendering(tmp_path):
    """The 3%/8% split survives to the published metrics and the rendered
    note, while the robustness score keeps using the 8% aggregate."""
    inputs = _inputs(clock_path_min_buffer=1, clock_path_max_buffer=2)
    inputs.emir = EmirFacts(
        max_ir_drop_pct=0.08,
        vdd_worst_drop_pct=0.03,
        vss_worst_bounce_pct=0.08,
        em_violations=0,
    )
    bundle = compute_features(inputs)
    robustness = evaluate_dimensions(bundle, inputs)["robustness"]

    # The dimension must carry both rails, otherwise the renderer has nothing
    # to show beyond the aggregate.
    reported = {feature.feature_id: feature.value for feature in robustness.features}
    assert reported["F_EMIR_IR_DROP_PCT"] == pytest.approx(0.08)
    assert reported["F_EMIR_VDD_WORST_DROP_PCT"] == pytest.approx(0.03)
    assert reported["F_EMIR_VSS_WORST_BOUNCE_PCT"] == pytest.approx(0.08)

    note = _robustness_note(SimpleNamespace(qor_record={"robustness": robustness}), inputs)
    assert "Worst voltage deviation: 8.00%" in note
    assert "VDD IR drop: 3.00%" in note
    assert "VSS ground bounce: 8.00%" in note

    # The rails are reported, not scored: an extreme VDD value must leave the
    # dimension alone while the aggregate stays at 8%.
    moved = _inputs(clock_path_min_buffer=1, clock_path_max_buffer=2)
    moved.emir = EmirFacts(
        max_ir_drop_pct=0.08,
        vdd_worst_drop_pct=0.50,
        vss_worst_bounce_pct=0.08,
        em_violations=0,
    )
    assert evaluate_dimensions(compute_features(moved), moved)["robustness"].value == (
        robustness.value
    )

    # Published metrics keep both ratios, not just the aggregate.
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, StepEnum.EMIR.value, None, None)
    build_step_space(step)
    payload = build_qor_metrics_payload(
        workspace,
        step,
        StepMetrics(
            data={
                "emir_ir_drop_ratio": 0.08,
                "emir_vdd_worst_drop_ratio": 0.03,
                "emir_vss_worst_bounce_ratio": 0.08,
                "emir_em_violation_count": 0,
            }
        ),
    )
    published = {record["id"]: record["value"] for record in payload["metrics"]}
    assert published["emir_vdd_worst_drop_ratio"] == pytest.approx(0.03)
    assert published["emir_vss_worst_bounce_ratio"] == pytest.approx(0.08)
    assert published["emir_ir_drop_ratio"] == pytest.approx(0.08)


@pytest.mark.parametrize(
    ("values", "status"),
    [
        ({"area": 100}, "YELLOW"),
        ({"timing": 39, "interconnect": 100, "area": 100, "power": 100, "robustness": 100}, "RED"),
        (
            {"timing": 100, "interconnect": 100, "area": 55, "power": 100, "robustness": 100},
            "YELLOW",
        ),
    ],
)
def test_interim_uses_same_capped_projection_as_verified_design(values, status):
    dims = {k: QorDimension(k, v, "PASS", []) for k, v in values.items()}
    summary = evaluate_scalar_summary(Feasibility("PASS", []), dims, "balanced")
    assert summary.status == status
    for feasibility in ("NOT_VERIFIED", "UNKNOWN"):
        assert evaluate_interim_summary(Feasibility(feasibility, []), dims, "balanced") == summary
        assert evaluate_scalar_summary(Feasibility(feasibility, []), dims, "balanced").score is None
    for feasibility in ("PASS", "PHYSICAL_FAIL"):
        assert evaluate_interim_summary(Feasibility(feasibility, []), dims, "balanced") is None
    assert evaluate_interim_summary(Feasibility("UNKNOWN", []), {}, "balanced") is None


def test_partial_workspace_report_snapshot_and_rendering(tmp_path):
    ws = make_loader_workspace(tmp_path, {"placement": "Success", "post_floorplan": "Success"})
    root = Path(ws.directory)
    params = root / "home/params.toml"
    original = params.read_text()
    params.write_text(
        original + '\n[params.qor]\ncalibration_preset="aggressive"\npower_baseline_w=0.01\n'
    )
    for step, area in (("placement", 30), ("post_floorplan", 25)):
        write_json(
            root / STEP_DIRECTORIES[step] / "feature/current.db.json",
            {
                "Design Layout": {"die_area": 300, "core_area": 100},
                "Instances": {"iopads": {"area": 20}, "logic": {"area": area}},
            },
        )
    inputs = load_workspace_qor_inputs(ws)
    assert inputs.power_budget_uw == inputs.power_baseline_uw == 10000
    bundle = compute_features(inputs)
    assert bundle.pad_limited and bundle.area_growth == 1.2 and bundle.std_cell_utilization == 0.3
    analysis = build_qor_analysis(ws)
    assert analysis.scalar_summary.score is None and analysis.interim_summary is not None
    assert analysis.interim_summary.score == pytest.approx(90.0)
    assert validate_report(analysis.to_dict()) == []
    extension = build_qor_snapshot_extension(analysis, [])
    assert validate_qor_snapshot_extension(extension)
    assert (
        extension["scoringEngine"],
        extension["interimStatus"],
        extension["calibrationPreset"],
    ) == ("qor-v4", "YELLOW", "aggressive")
    text = render_qor_analysis(analysis, inputs)
    assert all(s in text for s in ("INTERIM PROGRESS", "Calibration", "aggressive", "pad-limited"))
    params.write_text(
        original + '\n[params.qor]\ncalibration_preset="experiment"\n'
        "power_budget_w=0.02\npower_baseline_w=0.01\n"
    )
    inputs = load_workspace_qor_inputs(ws)
    assert inputs.power_budget_uw == 20000 and inputs.calibration_preset == "default"
    assert any("experiment" in warning for warning in inputs.config_warnings)


def test_passed_feasibility_with_thin_margin_has_specific_advisories():
    inputs = _inputs(sta_hold_wns=0.02)
    for key, value in (("power_analysis_dynamic_uw", 5), ("power_analysis_leakage_uw", 4)):
        inputs.metrics[key] = make_metric(key, value, step="power_analysis")
    inputs.emir = EmirFacts(max_ir_drop_pct=0.051)
    bundle = compute_features(inputs)
    diagnoses = build_diagnoses(
        Feasibility("PASS", []), evaluate_dimensions(bundle, inputs), bundle, inputs
    )
    assert {(d.diagnosis_id, d.state) for d in diagnoses} == {
        ("diag.sta.hold_margin_thin", "WATCH"),
        ("diag.power.leakage_high", "WATCH"),
        ("diag.emir.ir_drop_elevated", "WATCH"),
        ("diag.quality.robustness", "WATCH"),
    }


def test_projection_roundoff_stays_within_snapshot_limits():
    dims = {k: QorDimension(k, 100, "PASS", []) for k in ("timing", "area")}
    assert evaluate_scalar_summary(Feasibility("PASS", []), dims, "balanced").score == 100


def test_report_accepts_v3_and_validates_optional_v4_fields(tmp_path):
    report = build_qor_analysis(make_loader_workspace(tmp_path, {})).to_dict()
    report.pop("interim_summary")
    report.pop("calibration_preset")
    assert not validate_report(dict(report, scoring_engine="qor-v3"))
    for extra in (
        {"scoring_engine": "qor-v5"},
        {"calibration_preset": ""},
        {"calibration_preset": False},
        {"interim_summary": []},
        {"interim_summary": {"profile": "balanced", "status": "YELLOW", "weights": {}}},
        {"interim_summary": dict(report["scalar_summary"], coverage=1.1)},
    ):
        assert validate_report(report | extra)


def test_signal_length_adds_same_stage_consistency_without_net_mapping():
    from chipcompiler.analysis.qor.evidence import evaluate_evidence

    inputs = _inputs(place_hpwl=100, route_wirelength=150)
    bundle = compute_features(inputs)
    assert bundle.compatibility and bundle.compatibility.status == "INCOMPATIBLE"
    assert evaluate_evidence(inputs, bundle).consistency is None
    for signal, expected in ((90, 1.0), (160, 0.0)):
        inputs.layout_route = LayoutRouteFacts(route_signal_wirelength=signal)
        bundle = compute_features(inputs)
        assert bundle.i_total is None
        assert evaluate_evidence(inputs, bundle).consistency == expected


def test_deduplication_retains_the_highest_priority_intervention():
    from dataclasses import replace

    from chipcompiler.analysis.qor.interventions import prioritize
    from chipcompiler.analysis.qor.models import Diagnosis, Intervention

    item = Intervention("Adjust density", "TIER_2_BOTTLENECK", "HIGH", "place.target_density")
    first = Diagnosis("first", "WATCH", 0.75, "HIGH", [], [], "", [], [item], "HIGH")
    lower = replace(
        first, diagnosis_id="second", severity=0.1, interventions=[replace(item, confidence="LOW")]
    )
    assert prioritize([lower, first]) == [item]


def test_drv_gate_magnitude_uses_net_population():
    inputs = _inputs(sta_max_fanout_violation_count=2)
    inputs.layout_route = LayoutRouteFacts(route_net_count=10_000)
    bundle = compute_features(inputs)
    diags = build_diagnoses(
        evaluate_feasibility(inputs), evaluate_dimensions(bundle, inputs), bundle, inputs
    )
    gate = next(d for d in diags if d.diagnosis_id == "diag.signoff.gate_max_fanout")
    assert gate.severity == pytest.approx(0.50 + 0.25 * (2 / 100))
