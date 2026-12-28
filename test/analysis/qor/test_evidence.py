import pytest

from chipcompiler.analysis.qor.evidence import evaluate_evidence
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.loader import CornerSlack, load_workspace_qor_inputs
from chipcompiler.data.step import STEP_DIRECTORIES
from test.analysis.qor.helpers import (
    gcd_metrics,
    loader_metric,
    make_inputs,
    make_loader_workspace,
    write_step_payload,
)


def _evidence(inputs):
    bundle = compute_features(inputs)
    return evaluate_evidence(inputs, bundle)


class TestEvidenceIndex:
    def test_complete_evidence_is_high(self):
        evidence = _evidence(make_inputs(gcd_metrics(), corners=[], tclk_ns=20.0))
        assert evidence.state == "HIGH"
        assert evidence.index == pytest.approx(100.0)

    def test_no_analyzed_steps_is_not_verified(self):
        evidence = _evidence(make_inputs())
        assert evidence.index is None
        assert evidence.state == "NOT_VERIFIED"

    def test_parse_failures_degrade_integrity(self):
        inputs = make_inputs(gcd_metrics())
        inputs.parse_failures = 1
        inputs.analyzed_steps = list(inputs.analyzed_steps)
        evidence = _evidence(inputs)
        assert evidence.integrity == pytest.approx(0.0)
        assert evidence.state == "INSUFFICIENT"

    def test_invalid_selectors_reduce_integrity(self):
        inputs = make_inputs(gcd_metrics())
        inputs.analyzed_steps = ["sta", "routing"]
        inputs.invalid_selector_count = 1
        evidence = _evidence(inputs)
        assert evidence.integrity == pytest.approx(1.0 - 1 / 2)

    def test_missing_sta_corners_degrade_coverage(self):
        metrics = gcd_metrics()
        metrics["sta_missing_corner_count"].value = 1
        evidence = _evidence(make_inputs(metrics))
        # STA loads 1/2; RCX loads 2/2 -> coverage averages to 0.75.
        assert evidence.coverage == pytest.approx(0.75)
        assert evidence.state == "MODERATE"

    def test_consistency_c2_detects_ws_nvp_contradiction(self):
        metrics = gcd_metrics()
        metrics["sta_setup_wns"].value = -0.5  # WS < 0 but NVP == 0
        evidence = _evidence(make_inputs(metrics))
        # C1 drops out (INCOMPATIBLE), C2 fails, C3 passes.
        assert evidence.consistency == pytest.approx(0.5)

    def test_consistency_c1_not_applicable_when_incompatible(self):
        evidence = _evidence(make_inputs(gcd_metrics()))
        # Route side is INCOMPATIBLE (CTS ran), so C1 drops out.
        assert evidence.consistency == pytest.approx(1.0)

    def test_c2_is_not_applied_across_different_scopes(self):
        metrics = gcd_metrics()
        metrics["sta_setup_wns"].scope = "project"
        metrics["sta_setup_violation_count"].scope = "corner"
        evidence = _evidence(make_inputs(metrics))
        assert evidence.consistency == pytest.approx(1.0)

    def test_setup_only_corners_cap_evidence_at_moderate(self):
        evidence = _evidence(
            make_inputs(
                gcd_metrics(),
                corners=[CornerSlack("single", 1.0, None, None, None)],
                sta_setup_only=True,
            )
        )
        assert evidence.state == "MODERATE"

    def test_zero_expected_corners_is_not_a_division_error(self):
        metrics = gcd_metrics()
        for metric_id in ("sta_expected_corner_count", "sta_missing_corner_count"):
            metrics[metric_id].value = 0
        evidence = _evidence(make_inputs(metrics))
        assert evidence.coverage == pytest.approx(1.0)  # RCX-only coverage

    @pytest.mark.parametrize(
        ("metric_id", "values"),
        [
            ("core_utilization", [-0.3]),
            ("core_utilization", [52.0]),
            ("core_utilization", [2.0, 2.0]),
            ("place_hpwl", [10.0, 20.0]),
        ],
    )
    def test_dropped_metrics_lower_integrity_through_loader(self, tmp_path, metric_id, values):
        workspace = make_loader_workspace(tmp_path, {"placement": "Success", "routing": "Success"})
        write_step_payload(
            workspace.directory,
            STEP_DIRECTORIES["placement"],
            [loader_metric(metric_id, value) for value in values],
        )
        write_step_payload(
            workspace.directory,
            STEP_DIRECTORIES["routing"],
            [loader_metric("route_wirelength", 100.0)],
        )
        inputs = load_workspace_qor_inputs(workspace)
        evidence = _evidence(inputs)

        assert (inputs.metric_integrity_failures, evidence.integrity, evidence.index) == (
            1,
            0.5,
            50.0,
        )


class TestPerCornerConsistency:
    @staticmethod
    def _corners(setup_ws=16.622, setup_nvp=0):
        return [
            CornerSlack("a", setup_ws, 0.1, setup_nvp, 0),
            CornerSlack("b", 18.98, 0.1, 0, 0),
        ]

    def test_consistent_corners_keep_consistency_full(self):
        evidence = _evidence(make_inputs(gcd_metrics(), corners=self._corners()))
        assert evidence.consistency == pytest.approx(1.0)

    def test_corner_ws_nvp_contradiction_lowers_consistency(self):
        evidence = _evidence(make_inputs(gcd_metrics(), corners=self._corners(setup_nvp=2)))
        assert evidence.consistency is not None
        assert evidence.consistency < 1.0

    def test_hold_corner_ws_nvp_contradiction_lowers_consistency(self):
        corners = [
            CornerSlack("a", 16.622, -0.05, 0, 0),
            CornerSlack("b", 18.98, 0.1, 0, 0),
        ]
        evidence = _evidence(make_inputs(gcd_metrics(), corners=corners))
        assert evidence.consistency is not None
        assert evidence.consistency < 1.0

    def test_corner_vs_aggregate_disagreement_lowers_consistency(self):
        metrics = gcd_metrics()
        metrics["sta_hold_wns"].value = 0.5  # corners report 0.1
        evidence = _evidence(make_inputs(metrics, corners=self._corners()))
        assert evidence.consistency is not None
        assert evidence.consistency < 1.0

    def test_missing_corner_is_left_to_coverage(self):
        evidence = _evidence(make_inputs(gcd_metrics(), corners=self._corners()[:1]))
        assert evidence.consistency == pytest.approx(1.0)
