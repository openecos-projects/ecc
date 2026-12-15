from types import SimpleNamespace

import pytest

from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.feasibility import evaluate_feasibility
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.scoring import PROFILES, evaluate_scalar_summary
from test.analysis.qor.helpers import gcd_corners, gcd_metrics, make_inputs


def _summary(inputs):
    bundle = compute_features(inputs)
    dimensions = evaluate_dimensions(bundle, inputs)
    feasibility = evaluate_feasibility(inputs)
    return evaluate_scalar_summary(feasibility, dimensions, inputs.profile), dimensions


class TestScalarSummary:
    def test_spec_reference_gcd_projection(self):
        # Spec §12.1 with the D-C place ladder: all four evaluated dims
        # renormalize over weights (0.30+0.25+0.15+0.15)/0.85.
        summary, _ = _summary(make_inputs(gcd_metrics(), corners=gcd_corners(), tclk_ns=20.0))
        assert summary.score == pytest.approx(94.119, abs=0.01)
        assert summary.status == "GREEN"

    def test_spec_reference_weighted_mean_formula(self):
        # Pin the documented §12.1 weighted-mean formula itself:
        # (0.30*100 + 0.25*75.434 + 0.15*100 + 0.15*94.105) / 0.85 = 91.7.
        weights = PROFILES["balanced"]
        score = (
            weights["timing"] * 100.0
            + weights["interconnect"] * 75.434
            + weights["area"] * 100.0
            + weights["robustness"] * 94.105
        ) / (weights["timing"] + weights["interconnect"] + weights["area"] + weights["robustness"])
        assert score == pytest.approx(91.7, abs=0.05)

    def test_physical_fail_vetoes_to_zero(self):
        metrics = gcd_metrics()
        metrics["drc_count"].value = 1
        summary, dimensions = _summary(make_inputs(metrics, tclk_ns=20.0))
        assert summary.score == 0.0
        assert summary.status == "FAIL"
        # Excellent other dimensions cannot mask the failure.
        assert dimensions["area"].value == pytest.approx(100.0)

    def test_zero_area_quality_does_not_veto_clean_physical_feasibility(self):
        metrics = gcd_metrics()
        metrics["core_utilization"].value = 1.0
        summary, dimensions = _summary(make_inputs(metrics, tclk_ns=20.0))
        assert dimensions["area"].value == pytest.approx(0.0)
        assert summary.score == pytest.approx(65.882, abs=0.01)
        assert summary.status == "ORANGE"

    def test_not_verified_is_not_rated(self):
        states = {
            step: "Success"
            for step in ("synthesis", "post_floorplan", "placement", "cts", "routing")
        }
        states["drc"] = "Unstart"
        summary, _ = _summary(make_inputs(gcd_metrics(), states))
        assert summary.score is None
        assert summary.status == "NOT_RATED"

    def test_missing_dimensions_renormalize(self):
        # Robustness (no corners, no CTS depths) and power (no budget)
        # evaluate to null while all signoff gates pass; the remaining
        # weights renormalize instead of compressing the score scale.
        metrics = {
            metric_id: record
            for metric_id, record in gcd_metrics().items()
            if not metric_id.startswith(("clock_path_", "cts_buffer", "cts_inverter", "rcx_worst_"))
        }
        summary, _ = _summary(make_inputs(metrics, tclk_ns=20.0))
        assert summary.score == pytest.approx(100.0)
        assert summary.status == "GREEN"
        # The composite is unchanged, but the band is provisional: only
        # 0.70 of the balanced weight was evaluated.
        assert summary.coverage == pytest.approx(0.70)
        assert summary.band_provisional is True

    def test_full_coverage_is_not_provisional(self):
        feasibility = SimpleNamespace(status="PASS")
        full = {key: SimpleNamespace(value=95.0) for key in PROFILES["balanced"]}
        summary = evaluate_scalar_summary(feasibility, full, "balanced")
        assert summary.coverage == pytest.approx(1.0)
        assert summary.band_provisional is False
        partial = dict(full, power=SimpleNamespace(value=None))
        summary = evaluate_scalar_summary(feasibility, partial, "balanced")
        assert summary.score == pytest.approx(95.0)
        assert summary.coverage == pytest.approx(0.85)
        assert summary.band_provisional is True

    def test_reference_gcd_is_provisional(self):
        summary, _ = _summary(make_inputs(gcd_metrics(), corners=gcd_corners(), tclk_ns=20.0))
        assert summary.coverage == pytest.approx(0.85)
        assert summary.band_provisional is True

    def test_veto_and_not_rated_carry_no_coverage(self):
        states = {
            step: "Success"
            for step in ("synthesis", "post_floorplan", "placement", "cts", "routing")
        }
        states["drc"] = "Unstart"
        summary, _ = _summary(make_inputs(gcd_metrics(), states))
        assert summary.coverage is None
        assert summary.band_provisional is False

    def test_profile_weights_change_ranking(self):
        base = make_inputs(gcd_metrics(), corners=gcd_corners(), tclk_ns=20.0)
        bundle = compute_features(base)
        dimensions = evaluate_dimensions(bundle, base)
        feasibility = evaluate_feasibility(base)
        balanced = evaluate_scalar_summary(feasibility, dimensions, "balanced").score
        critical = evaluate_scalar_summary(feasibility, dimensions, "timing_critical").score
        # All-evaluated-dimensions-near-100 keeps both high; timing_critical
        # weights its 100-score timing dimension higher than balanced does.
        assert balanced is not None
        assert critical is not None
        assert critical >= balanced

    def test_unknown_profile_falls_back_to_balanced(self):
        inputs = make_inputs(gcd_metrics(), corners=gcd_corners(), tclk_ns=20.0)
        bundle = compute_features(inputs)
        dimensions = evaluate_dimensions(bundle, inputs)
        feasibility = evaluate_feasibility(inputs)
        summary = evaluate_scalar_summary(feasibility, dimensions, "nonexistent")
        assert summary.profile == "nonexistent"
        assert summary.weights == PROFILES["balanced"]
