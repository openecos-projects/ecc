import pytest

from chipcompiler.analysis.qor.calibration import TAU_AREA_HARD_MAX, psi_cost
from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.loader import CornerSlack
from test.analysis.qor.helpers import gcd_corners, gcd_metrics, make_inputs, make_metric


def _dimensions(inputs):
    bundle = compute_features(inputs)
    return bundle, evaluate_dimensions(bundle, inputs)


class TestTimingQuality:
    def test_positive_margins_differentiate(self):
        # +50ps of a 1ns clock (5% guardband) receives 90 points.
        _, dims = _dimensions(
            make_inputs({"sta_setup_wns": make_metric("sta_setup_wns", 0.05)}, tclk_ns=1.0)
        )
        assert dims["timing"].value == pytest.approx(90.0)

    def test_small_positive_margin_is_partial(self):
        _, dims = _dimensions(
            make_inputs({"sta_setup_wns": make_metric("sta_setup_wns", 0.025)}, tclk_ns=1.0)
        )
        assert dims["timing"].value == pytest.approx(70.0)

    def test_zero_slack_is_fifty(self):
        _, dims = _dimensions(
            make_inputs({"sta_setup_wns": make_metric("sta_setup_wns", 0.0)}, tclk_ns=1.0)
        )
        assert dims["timing"].value == pytest.approx(50.0)
        assert dims["timing"].state == "FAIL"

    def test_negative_slack_scores_below_fifty_and_fails(self):
        _, dims = _dimensions(
            make_inputs({"sta_setup_wns": make_metric("sta_setup_wns", -0.1)}, tclk_ns=1.0)
        )
        assert 0.0 <= dims["timing"].value < 50.0
        assert dims["timing"].state == "FAIL"

    def test_monotone_in_signed_slack(self):
        values = []
        for ws in (-0.2, -0.1, 0.0, 0.01, 0.05, 0.2):
            _, dims = _dimensions(
                make_inputs({"sta_setup_wns": make_metric("sta_setup_wns", ws)}, tclk_ns=1.0)
            )
            values.append(dims["timing"].value)
        assert values == sorted(values)

    def test_missing_tclk_is_unknown_not_zero(self):
        _, dims = _dimensions(make_inputs({"sta_setup_wns": make_metric("sta_setup_wns", 0.5)}))
        assert dims["timing"].value is None
        assert dims["timing"].state == "UNKNOWN"


class TestInterconnectQuality:
    def test_place_ladder_under_preferred_threshold_is_full_credit(self):
        # GCD ladder: I_place = 3812/3143.52 = 1.213 <= tau_pref, S_cong small.
        _, dims = _dimensions(make_inputs(gcd_metrics(), tclk_ns=20.0))
        assert dims["interconnect"].value == pytest.approx(100.0)

    def test_qi_matches_spec_calibration_for_itotal(self):
        # Pin the spec §12.1 calibration point: I_total=1.373, S_cong=0.
        assert 100.0 * psi_cost(1.373, 1.25, 1.75) == pytest.approx(75.4, abs=0.1)

    def test_congestion_multiplier_applies(self):
        metrics = gcd_metrics()
        metrics["place_rudy_utilization_max"].value = 2.0  # S_cong >= 1 -> zero credit
        metrics.pop("route_wirelength")
        _, dims = _dimensions(
            make_inputs(metrics, flow_states={"placement": "Success"}, tclk_ns=20.0)
        )
        assert dims["interconnect"].value == pytest.approx(0.0)


class TestAreaQuality:
    def test_target_interval_full_credit(self):
        _, dims = _dimensions(make_inputs(gcd_metrics(), tclk_ns=20.0))
        assert dims["area"].value == pytest.approx(100.0)

    def test_over_utilization_keeps_continuous_score_past_warning_bound(self):
        metrics = gcd_metrics()
        metrics["core_utilization"].value = 0.85
        _, dims = _dimensions(make_inputs(metrics))
        assert dims["area"].value == pytest.approx(100.0 * (0.90 - 0.85) / (0.90 - 0.78))
        assert dims["area"].state == "FAIL"

    def test_area_score_reaches_zero_only_at_hard_utilization_bound(self):
        metrics = gcd_metrics()
        metrics["core_utilization"].value = TAU_AREA_HARD_MAX
        _, dims = _dimensions(make_inputs(metrics))
        assert dims["area"].value == pytest.approx(0.0)
        assert dims["area"].state == "FAIL"

    def test_under_utilization_penalized(self):
        metrics = gcd_metrics()
        metrics["core_utilization"].value = 0.225
        _, dims = _dimensions(make_inputs(metrics))
        assert dims["area"].value == pytest.approx(50.0)

    def test_missing_utilization_is_unknown(self):
        metrics = gcd_metrics()
        del metrics["core_utilization"]
        _, dims = _dimensions(make_inputs(metrics))
        assert dims["area"].value is None
        assert dims["area"].state == "UNKNOWN"


class TestPowerQuality:
    def test_no_budget_is_unknown_not_zero(self):
        _, dims = _dimensions(make_inputs(gcd_metrics()))
        assert dims["power"].value is None
        assert dims["power"].state == "UNKNOWN"

    def test_budget_operating_points(self):
        metrics = gcd_metrics()
        for total, expected in (
            (0.0, 100.0),
            (700.0, 100.0),
            (850.0, 80.0),
            (1000.0, 60.0),
            (1150.0, 30.0),
            (1300.0, 0.0),
            (1500.0, 0.0),
        ):
            inputs = make_inputs(metrics, power_budget_uw=1000.0, power_total_uw=total)
            bundle = compute_features(inputs)
            dims = evaluate_dimensions(bundle, inputs)
            assert dims["power"].value == pytest.approx(expected), total


class TestRobustnessQuality:
    def test_spec_reference_value(self):
        _, dims = _dimensions(make_inputs(gcd_metrics(), corners=gcd_corners(), tclk_ns=20.0))
        assert dims["robustness"].value == pytest.approx(88.683, abs=0.01)

    def test_missing_pvt_renormalizes_to_cts_weight(self):
        metrics = gcd_metrics()
        metrics.pop("rcx_worst_coupling_capacitance_ff")
        metrics["clock_path_max_buffer"].value = 5
        metrics["clock_path_min_buffer"].value = 1
        _, dims = _dimensions(make_inputs(metrics, tclk_ns=20.0))
        assert dims["robustness"].value == pytest.approx(40.0)

    def test_single_corner_uses_zero_pvt_fallback(self):
        metrics = gcd_metrics()
        metrics["clock_path_max_buffer"].value = 100
        metrics["clock_path_min_buffer"].value = 20
        _, dims = _dimensions(
            make_inputs(
                metrics,
                corners=[CornerSlack("single", 0.0, None, None, None)],
                tclk_ns=20.0,
            )
        )
        assert dims["robustness"].value == pytest.approx(68.4)

    def test_missing_both_contributors_is_unknown(self):
        metrics = gcd_metrics()
        del metrics["clock_path_max_buffer"]
        del metrics["clock_path_min_buffer"]
        del metrics["rcx_worst_coupling_capacitance_ff"]
        _, dims = _dimensions(make_inputs(metrics))
        assert dims["robustness"].value is None
        assert dims["robustness"].state == "UNKNOWN"


class TestCalibrationContainment:
    def test_calibration_error_only_unknowns_its_dimension(self, monkeypatch):
        from chipcompiler.analysis.qor import dimensions as dims_mod
        from chipcompiler.analysis.qor.calibration import CalibrationError

        def _power(bundle, inputs):
            raise CalibrationError("non-finite clamp input: nan")

        monkeypatch.setattr(dims_mod, "_power", _power)
        _, dims = _dimensions(make_inputs(gcd_metrics(), tclk_ns=20.0))
        assert dims["power"].value is None
        assert dims["power"].state == "UNKNOWN"
        assert dims["timing"].value is not None


class TestScoreBounds:
    def test_inverted_cts_counts_preserve_independent_pvt_and_si(self):
        # Reproducer for the >100 composite: min_buffer > max_buffer used to
        # yield a negative imbalance and a robustness score above 100.
        metrics = gcd_metrics()
        metrics["clock_path_max_buffer"].value = 4
        metrics["clock_path_min_buffer"].value = 50
        _, dims = _dimensions(make_inputs(metrics, corners=gcd_corners(), tclk_ns=20.0))
        assert dims["robustness"].value == pytest.approx(81.138, abs=0.001)
        assert dims["robustness"].state == "PASS"

    def test_every_dimension_is_clamped_to_unit_scale(self, monkeypatch):
        from chipcompiler.analysis.qor import dimensions as dims_mod
        from chipcompiler.analysis.qor.models import QorDimension

        def _overflow(bundle, inputs):
            return QorDimension(key="power", value=227.9, state="PASS", features=[])

        def _underflow(bundle, inputs):
            return QorDimension(key="area", value=-12.0, state="FAIL", features=[])

        monkeypatch.setattr(dims_mod, "_power", _overflow)
        monkeypatch.setattr(dims_mod, "_area", _underflow)
        _, dims = _dimensions(make_inputs(gcd_metrics(), tclk_ns=20.0))
        assert dims["power"].value == 100.0
        assert dims["area"].value == 0.0

    def test_nonfinite_dimension_score_becomes_unknown(self, monkeypatch):
        from chipcompiler.analysis.qor import dimensions as dims_mod
        from chipcompiler.analysis.qor.models import QorDimension

        monkeypatch.setattr(
            dims_mod,
            "_power",
            lambda _b, _i: QorDimension(key="power", value=float("nan"), state="PASS", features=[]),
        )
        _, dims = _dimensions(make_inputs(gcd_metrics(), tclk_ns=20.0))
        assert dims["power"].value is None
        assert dims["power"].state == "UNKNOWN"


class TestPublishedOnlyFeaturesDoNotMoveScores:
    """Endpoint counts and hold TNS are published without a dimension penalty."""

    def test_scores_and_states_ignore_published_only_inputs(self):
        base_metrics = gcd_metrics()
        _, base = _dimensions(make_inputs(dict(base_metrics), tclk_ns=1.0, corners=gcd_corners()))

        stressed = dict(base_metrics)
        for metric_id, value in (
            ("sta_setup_tns", -1000.0),
            ("sta_hold_tns", -1000.0),
            ("sta_setup_violation_count", 9999),
            ("sta_hold_violation_count", 9999),
        ):
            stressed[metric_id] = make_metric(metric_id, value)
        _, after = _dimensions(
            make_inputs(
                stressed,
                tclk_ns=1.0,
                corners=gcd_corners(),
            )
        )
        for key, dimension in base.items():
            assert after[key].value == dimension.value
            assert after[key].state == dimension.state
            assert [f.feature_id for f in after[key].features] == [
                f.feature_id for f in dimension.features
            ]
