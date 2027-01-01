"""Regression cases for advisory risk and independently measured congestion."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from chipcompiler.analysis.qor import build_qor_analysis
from chipcompiler.analysis.qor.loader import QorInputs, load_workspace_qor_inputs
from chipcompiler.analysis.qor.models import StageTrajectory, StageTrajectoryPoint
from chipcompiler.analysis.qor.schema import validate_report
from chipcompiler.analysis.qor.triage import (
    congestion_core_util,
    current_std_ut,
    next_core_util,
    verified_route_overflow,
)
from chipcompiler.data.config_params.capabilities import recommendation_allowed
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.workspace.config import load_workspace_config, save_workspace_config
from chipcompiler.data.workspace.paths import workspace_config_paths
from test.analysis.qor.helpers import (
    FULL_FLOW,
    loader_metric,
    make_loader_workspace,
    make_metric,
    write_json,
    write_step_payload,
)
from test.flow_fixture import step_fields


def _assessment(inputs):
    with patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", return_value=inputs):
        report = build_qor_analysis(None).to_dict()
    assert validate_report(report) == []
    return report


def _patches(report):
    actions = report["prescriptions"] + [i for d in report["diagnoses"] for i in d["interventions"]]
    return [item["param_patch"] for item in actions if item.get("param_patch")]


def _routed(*, drc=0, overflow=None, dr=0, setup=0.038, hold=0.088):
    inputs = QorInputs(
        design="pipeline",
        flow_states={**FULL_FLOW, "pre_floorplan": "Success"},
        current_core_util_param=0.50,
        fixed_outline=False,
        tclk_ns=10,
    )
    for step, name, value in (
        ("synthesis", "synthesis_cell_count", 20792),
        ("routing", "route_la_total_overflow", overflow),
        ("routing", "route_dr_total_violation_count", dr),
        ("drc", "drc_count", drc),
        ("lvs", "lvs_count", 0),
        ("sta", "sta_setup_wns", setup),
        ("sta", "sta_hold_wns", hold),
        ("sta", "sta_setup_violation_count", int(setup < 0)),
        ("sta", "sta_hold_violation_count", int(hold < 0)),
        ("harden", "harden_artifact_missing_count", 0),
    ):
        if value is not None:
            inputs.metrics[name] = make_metric(name, value, step=step)
    return inputs


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (0.7, 0.65),
        (0.5, 0.45),
        (0.46, 0.41),
        (0.45, 0.4),
        (0.42, None),
        (0.4, None),
        (0.2, None),
        (True, None),
        (None, None),
        (float("inf"), None),
    ],
)
def test_step_must_be_exact_and_remain_within_policy(current, target):
    assert next_core_util(current) == target
    for fixed in (True, False, None):
        decision = congestion_core_util(
            current, route_la_total_overflow=2, drc_count=3, fixed_outline=fixed
        )
        assert decision == (target if fixed is False else None)


@pytest.mark.parametrize(
    ("drc", "la", "dr"),
    [(0, None, 0), (1, 4, 7), (50, None, 40), (0, 7, 0), (50, 0, 500)],
)
def test_isolated_violations_and_negative_timing_do_not_expand_area(drc, la, dr):
    inputs = _routed(drc=drc, overflow=la, dr=dr, setup=-1.1)
    inputs.verified_congestion_counts = True
    report = _assessment(inputs)
    assert "route.RT.-enable_timing" not in str(report)
    assert all("floorplan.core_util" not in settings for settings in _patches(report))
    default = next(
        r for r in report["prescriptions"] if r["root_cause_code"] == "setup.timing_shortfall"
    )
    assert not default["param_patch"] and not default["cli_command"]
    assert default["rerun_from_step"] is None


def test_confirmed_route_and_drc_issue_has_one_consistent_trial():
    inputs = _routed(drc=2, overflow=5, setup=-1.1)
    inputs.verified_congestion_counts = True
    report = _assessment(inputs)
    assert report["feasibility"]["status"] == "PHYSICAL_FAIL"
    actions = [r for r in report["prescriptions"] if r["param_patch"]]
    assert len(actions) == 1
    assert actions[0]["rerun_from_step"] == "pre_floorplan"
    assert _patches(report) == [{"floorplan.core_util": 0.45}] * 2  # recipe and diagnosis
    inputs.fixed_outline = True
    assert not _patches(_assessment(inputs))
    inputs.fixed_outline = False
    inputs.metrics["route_la_total_overflow"].step = "placement"
    assert not _patches(_assessment(inputs))


@pytest.mark.parametrize(
    ("hold", "restart", "expected"),
    [
        (-0.01, "routing", {"timing_opt.hold_margin": 0.14}),
        (-0.10, "cts", {"timing_opt.hold_margin": 0.14, "cts.skew_bound": "0.05"}),
    ],
)
def test_hold_repair_starts_at_the_owner_of_the_patch(hold, restart, expected):
    report = _assessment(_routed(hold=hold))
    [repair] = [
        row for row in report["prescriptions"] if row["root_cause_code"] == "hold.violation"
    ]
    assert (repair["rerun_from_step"], repair["param_patch"]) == (restart, expected)


def test_unsupported_member_prevents_both_views_of_a_coupled_recipe():
    inputs = _routed(hold=-0.10)
    first = _assessment(inputs)
    assert all(recommendation_allowed(k) for group in _patches(first) for k in group)
    assert any("cts.skew_bound" in group for group in _patches(first))
    with patch(
        "chipcompiler.analysis.qor.prescriptions.recommendation_allowed",
        side_effect=lambda key, **kwargs: key != "cts.skew_bound",
    ):
        assert not _patches(_assessment(inputs))


def test_unfinished_route_is_not_a_floorplan_diagnosis():
    inputs = _routed()
    inputs.flow_states["routing"] = "Invalid"
    report = _assessment(inputs)
    assert report["prescriptions"][0]["root_cause_code"] == "flow.pnr_incomplete"
    assert not _patches(report)


def test_warning_is_not_a_stop_and_does_not_override_routed_results():
    inputs = _routed()
    inputs.flow_states = {
        "placement": "Success",
        "cts": "Success",
        "routing": "Ongoing",
    }
    inputs.metrics = {
        key: make_metric(key, value, step="placement")
        for key, value in (
            ("place_rudy_utilization_max", 5),
            ("effective_std_cell_utilization", 0.98),
        )
    }
    inputs.stage_trajectory = StageTrajectory(
        points=[
            StageTrajectoryPoint("placement", std_ut=0.98),
            StageTrajectoryPoint("cts", std_ut=0.6901799505609223),
            StageTrajectoryPoint("filler", std_ut=1.0),
        ]
    )
    assert current_std_ut(inputs) == 0.6901799505609223
    report = _assessment(inputs)
    warning = report["pre_route_early_warning"]
    assert warning["triggered"] and warning["severity"] == "WATCH"
    assert warning["automatic_stop"] is False and warning["rerun_from_step"] is None
    assert len(warning["reasons"]) == 1 and "congestion" in warning["reasons"][0]
    assert report["prescriptions"] == []
    # Reports written by the older schema reader remain displayable.
    warning.pop("automatic_stop")
    warning["severity"] = "PRUNE"
    assert validate_report(report) == []
    inputs.flow_states["routing"] = "Success"
    warning = _assessment(inputs)["pre_route_early_warning"]
    assert not warning["triggered"] and not warning["reasons"]
    assert warning["severity"] == "NONE" and warning["automatic_stop"] is False


@pytest.fixture
def workspace(tmp_path):
    workspace = make_loader_workspace(tmp_path, FULL_FLOW)
    root = Path(workspace.directory)
    workspace.flow.data = json.loads((root / "home/flow.json").read_text())
    workspace.flow.data["steps"].insert(
        1,
        {
            "name": "pre_floorplan",
            "state": "Success",
            "tool": "ecc",
            **step_fields("pre_floorplan", "ecc"),
        },
    )
    for step, key, selector, value, feature in (
        ("drc", "drc_count", "/drc/number", 3, {"number": 3}),
        (
            "routing",
            "route_la_total_overflow",
            "/routing/LA/total_overflow",
            7,
            {"LA": {"total_overflow": 7}, "stage_measured": {"LA": True}},
        ),
    ):
        directory = STEP_DIRECTORIES[step]
        source = {"kind": "feature", "path": f"feature/{step}.step.json", "selector": selector}
        write_json(root / directory / source["path"], {step: feature})
        write_step_payload(
            root, directory, [loader_metric(key, value, unit="count", source=source)]
        )
    config = {"die_builder": {"mode": "die_util", "die_util": {"utilization": 0.50}}}
    write_json(workspace_config_paths(root)["floorplan"], config)
    assert _patches(build_qor_analysis(workspace).to_dict()) == [{"floorplan.core_util": 0.45}] * 2
    return workspace


def test_explicit_die_dimensions_override_active_utilization_mode(workspace):
    parameters = load_workspace_config(workspace.directory)
    parameters["die"] = {"size": [1600, 1500]}
    assert save_workspace_config(workspace.directory, parameters)
    assert load_workspace_qor_inputs(workspace).fixed_outline is True
    assert not _patches(build_qor_analysis(workspace).to_dict())


@pytest.mark.parametrize(
    ("step", "feature"),
    [
        ("routing", {"LA": {"total_overflow": 7}, "stage_measured": {"LA": False}}),
        ("routing", {"LA": {"total_overflow": 1}}),
        ("drc", {"number": 2}),
        ("drc", {"violations": [{}, {}, {}]}),
    ],
)
def test_stale_or_unverified_raw_counts_cannot_authorize_change(workspace, step, feature):
    root = Path(workspace.directory)
    path = root / STEP_DIRECTORIES[step] / "feature" / f"{step}.step.json"
    write_json(path, {step: feature})
    assert not _patches(build_qor_analysis(workspace).to_dict())


def test_la_requires_real_measurement_and_matching_cache():
    payload = {"routing": {"LA": {"total_overflow": 7}}}
    assert verified_route_overflow(payload, 7) == 7
    for value in (6, "7", True, None):
        assert verified_route_overflow(payload, value) is None
    assert verified_route_overflow({**payload, "run": {"state": "Incomplete"}}, 7) is None


def test_unproven_lec_blocks_edits_even_when_multiple_gates_fail():
    inputs = _routed(drc=5, overflow=1, hold=-0.1, setup=-1)
    inputs.flow_states["post_route_lec"] = "Success"
    inputs.lec_status = "failed"
    inputs.verified_congestion_counts = True
    report = _assessment(inputs)
    assert not _patches(report)
    assert "physical.lec_fail" in {rx["root_cause_code"] for rx in report["prescriptions"]}


@pytest.mark.parametrize("step", ["routing", "drc"])
def test_missing_or_invalid_run_state_is_not_an_observation(workspace, step):
    root = Path(workspace.directory)
    path = root / STEP_DIRECTORIES[step] / "feature" / f"{step}.step.json"
    raw = json.loads(path.read_text())
    for state in (None, "Success", {}, {"state": "Error"}):
        write_json(path, {**raw, "run": state})
        assert not _patches(build_qor_analysis(workspace).to_dict())


@pytest.mark.parametrize("previous", [0.14, 0.2])
def test_residual_hold_never_lowers_or_repeats_an_existing_margin(previous):
    inputs = _routed(hold=-0.1)
    inputs.current_hold_margin = previous
    report = _assessment(inputs)
    assert not _patches(report)
    assert any(r["recommended_recipe"] == "inspect_hold_paths" for r in report["prescriptions"])


def test_skipped_routing_cannot_receive_a_hold_recipe():
    inputs = _routed(hold=-0.1)
    inputs.skipped_steps = frozenset({"routing"})
    assert not _patches(_assessment(inputs))
    del inputs.flow_states["routing"]
    inputs.skipped_steps = frozenset()
    assert not _patches(_assessment(inputs))


@pytest.mark.parametrize(
    "change",
    [
        {"step": "placement"},
        {"status": "invalid"},
        {"integrity": {"invalid_metric_source_ids": ["route_la_total_overflow"]}},
        {"integrity": {"status": "invalid"}},
        {"integrity": {"invalid_metric_source_ids": 1}},
    ],
)
def test_invalid_route_cache_cannot_authorize_a_change(workspace, change):
    root = Path(workspace.directory)
    path = root / STEP_DIRECTORIES["routing"] / "analysis/qor_metrics.json"
    data = json.loads(path.read_text())
    write_json(path, {**data, **change})
    assert not _patches(build_qor_analysis(workspace).to_dict())


def test_only_pre_filler_effective_density_is_used_for_comparison(workspace):
    root = Path(workspace.directory)
    key = "effective_std_cell_utilization"
    for step, scope, ratio in (
        ("placement", "placement", 0.56),
        ("cts", "cts", 0.65),
        ("routing", "final_route", 0.69),
        ("sta", "all_configured_corners", 1),
    ):
        write_step_payload(
            root, STEP_DIRECTORIES[step], [loader_metric(key, ratio, unit="ratio", scope=scope)]
        )
    assert current_std_ut(load_workspace_qor_inputs(workspace)) == 0.69
    for row in (
        loader_metric(key, 0.91, unit="ratio", scope="final_lvs"),
        loader_metric(key, 91, unit="percent", scope="final_route"),
        loader_metric("core_utilization", 0.94, unit="ratio", scope="final_route"),
    ):
        write_step_payload(root, STEP_DIRECTORIES["routing"], [row])
        assert current_std_ut(load_workspace_qor_inputs(workspace)) == 0.65
