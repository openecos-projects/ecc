import pytest

from chipcompiler.analysis.qor.calibration import (
    CalibrationError,
    clamp01,
    psi_cost,
    psi_target,
    suggested_frequency_mhz,
)


class TestPsiCost:
    def test_preferred_plateau_gives_full_credit(self):
        # Approaching the geometric lower bound is never penalized.
        assert psi_cost(1.05, 1.25, 1.75) == 1.0
        assert psi_cost(1.20, 1.25, 1.75) == 1.0
        assert psi_cost(1.25, 1.25, 1.75) == 1.0

    def test_linear_penalty_slope(self):
        assert psi_cost(1.50, 1.25, 1.75) == pytest.approx(0.5)
        assert psi_cost(1.75, 1.25, 1.75) == 0.0

    def test_beyond_failure_is_clamped_to_zero(self):
        assert psi_cost(2.5, 1.25, 1.75) == 0.0

    def test_monotone_non_increasing(self):
        scores = [psi_cost(x / 100.0, 1.25, 1.75) for x in range(100, 200, 5)]
        assert scores == sorted(scores, reverse=True)

    def test_invalid_thresholds_rejected(self):
        with pytest.raises(CalibrationError):
            psi_cost(1.0, 1.75, 1.25)


class TestPsiTarget:
    def test_target_interval_full_credit(self):
        assert psi_target(0.52, 0.45, 0.70, 0.85) == 1.0
        assert psi_target(0.45, 0.45, 0.70, 0.85) == 1.0
        assert psi_target(0.70, 0.45, 0.70, 0.85) == 1.0

    def test_under_allocation_penalized(self):
        assert psi_target(0.225, 0.45, 0.70, 0.85) == pytest.approx(0.5)

    def test_over_allocation_penalized(self):
        assert psi_target(0.85, 0.45, 0.70, 1.0) == pytest.approx(0.5)
        assert psi_target(0.775, 0.45, 0.70, 0.85) == pytest.approx(0.5)

    def test_over_allocation_reaches_zero_only_at_hard_upper_bound(self):
        assert psi_target(0.925, 0.45, 0.70, 1.0) == pytest.approx(0.25)
        assert psi_target(1.0, 0.45, 0.70, 1.0) == 0.0

    def test_negative_value_floors_at_zero(self):
        assert psi_target(-0.3, 0.45, 0.70, 1.0) == 0.0

    def test_strict_positivity_required(self):
        with pytest.raises(CalibrationError):
            psi_target(0.1, 0.0, 0.7, 0.85)


class TestClamp01:
    def test_clamps(self):
        assert clamp01(-0.5) == 0.0
        assert clamp01(0.25) == 0.25
        assert clamp01(1.5) == 1.0


class TestSuggestedFrequencyMhz:
    # Guard band = 0.20 * 20ns = 4ns with the default fraction.
    def test_slack_inside_the_guard_band_suggests_nothing(self):
        assert suggested_frequency_mhz(20.0, 0.0, 0.20) is None
        assert suggested_frequency_mhz(20.0, 2.0, 0.20) is None
        assert suggested_frequency_mhz(20.0, 4.0, 0.20) is None  # band edge

    def test_failing_setup_retargets_slower_with_the_guard_kept(self):
        # period = 20 - (-2) + 4 = 26ns -> 38.46 MHz.
        assert suggested_frequency_mhz(20.0, -2.0, 0.20) == pytest.approx(1000 / 26)

    def test_excess_margin_retargets_faster_with_the_guard_kept(self):
        # period = 20 - 16.622 + 4 = 7.378ns -> 135.54 MHz.
        assert suggested_frequency_mhz(20.0, 16.622, 0.20) == pytest.approx(1000 / 7.378, rel=1e-6)

    def test_impossible_slack_is_not_invented_into_a_target(self):
        # Slack beyond the period implies a non-positive retarget period.
        assert suggested_frequency_mhz(20.0, 25.0, 0.20) is None

    def test_invalid_inputs_yield_no_suggestion(self):
        assert suggested_frequency_mhz(0.0, -1.0, 0.20) is None
        assert suggested_frequency_mhz(-20.0, -1.0, 0.20) is None
        assert suggested_frequency_mhz(float("nan"), -1.0, 0.20) is None
        assert suggested_frequency_mhz(20.0, float("inf"), 0.20) is None
        assert suggested_frequency_mhz(20.0, -1.0, float("nan")) is None
