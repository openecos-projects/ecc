"""Only independently cross-checked, read-only QoR references reach tuning."""

import json
import os
from datetime import datetime
from unittest.mock import patch

import pytest

from chipcompiler.analysis.qor import build_qor_analysis
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.analysis.quality.tuning.qor import qor_hints
from chipcompiler.data.parameter_schema import lookup_schema
from chipcompiler.data.step.projection import results_digest
from chipcompiler.engine.snapshot.qor import build_qor_snapshot_extension
from test.analysis.qor.helpers import gcd_corners, gcd_metrics, make_inputs
from test.analysis.quality.conftest import write_json

_STRATEGY = "synthesis.strategy"
_PADDING = "place.cell_padding_sites"
_SCOPED = f"placement:{_PADDING}"


@pytest.fixture
def parameters():
    schema = lookup_schema(_STRATEGY)
    assert schema is not None
    return {
        "records": [
            {
                "key": _STRATEGY,
                "step": None,
                "firstAffected": "synthesis",
                "outputOnly": False,
                "type": schema.type,
                "choices": list(schema.choices or ()),
            },
            {
                "key": _SCOPED,
                "step": "placement",
                "firstAffected": "placement",
                "outputOnly": False,
                "type": "int",
            },
        ]
    }


@pytest.fixture
def ws(chip_project) -> Workspace:
    # Use the actual producer contracts without loading any configured priors.
    root, add = chip_project
    inputs = make_inputs(gcd_metrics(), corners=gcd_corners(), tclk_ns=20.0)
    path = add(steps=tuple(inputs.flow_states))
    inputs.workspace_path = str(path)
    with patch("chipcompiler.analysis.qor.load_workspace_qor_inputs", return_value=inputs):
        report = build_qor_analysis(None).to_dict()
    write_json(path / "home/qor_report.json", report)
    flow = json.loads((path / "home/flow.json").read_text())
    stamp = datetime.fromisoformat(report["timestamp"]).timestamp()
    flow["step_results_digest"] = results_digest(flow["steps"])
    write_json(path / "home/flow.json", flow)
    run = {
        "workspace_id": path.name,
        "run_id": flow["run_id"],
        "started_at": stamp - 10,
        "finished_at": stamp - 1,
        "state": "succeeded",
    }
    write_json(path / "log" / f"{run['run_id']}.run.json", run)
    snapshot = json.loads((path / "home/engineering-snapshot.json").read_text())
    snapshot["workspaceSpec"]["design"]["name"] = report["design"]
    snapshot["flow"] = flow
    snapshot["qorSnapshotExtension"] = build_qor_snapshot_extension(report, [])
    write_json(path / "home/engineering-snapshot.json", snapshot)
    return Project(root).workspace(path.name)


def _expected() -> tuple[list[dict], list[str]]:
    return [{"key": _STRATEGY, "value": "AREA 2", "origin": "timing.over_provisioned"}], []


def _patched_intervention(ws: Workspace) -> dict:
    return next(i for i in ws.qor["diagnoses"][0]["interventions"] if i.get("param_patch"))


def test_report_and_diagnosis_are_one_reference_and_never_a_command(ws, parameters):
    assert qor_hints(ws, parameters) == _expected()
    del ws.qor["prescriptions"]
    assert qor_hints(ws, parameters) == _expected()
    assert ws.unchanged()


def test_scoped_patches_resolve_only_in_the_named_step(ws, parameters):
    rx = ws.qor["prescriptions"][0]
    del _patched_intervention(ws)["param_patch"]
    rx["rerun_from_step"] = "placement"
    for key in (_PADDING, _SCOPED):
        rx["param_patch"] = {key: 0}
        assert qor_hints(ws, parameters) == (
            [{"key": _SCOPED, "value": 0, "origin": rx["root_cause_code"]}],
            [],
        )
    rx.update(rerun_from_step="cts", param_patch={_PADDING: 0})
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])
    rx["param_patch"] = {_SCOPED: 0}
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_multifield_prescription_cannot_fall_back_to_a_single_diagnosis(ws, parameters):
    ws.qor["prescriptions"][0]["param_patch"][_SCOPED] = 0
    assert qor_hints(ws, parameters) == ([], ["qor_coupled_parameters", "qor_unverified"])


def test_matching_combined_edits_are_intentionally_excluded_without_a_provenance_warning(
    ws, parameters
):
    rx = ws.qor["prescriptions"][0]
    rx["param_patch"][_SCOPED] = 1
    _patched_intervention(ws)["param_patch"] = dict(rx["param_patch"])
    assert qor_hints(ws, parameters) == ([], ["qor_coupled_parameters"])
    del ws.qor["prescriptions"]
    assert qor_hints(ws, parameters) == ([], ["qor_coupled_parameters"])


def test_grouped_diagnosis_blocks_an_independent_prescription_for_just_one_member(ws, parameters):
    diagnosis = ws.qor["diagnoses"][0]
    diagnosis.pop("root_cause_code")
    _patched_intervention(ws)["param_patch"][_SCOPED] = 1
    assert qor_hints(ws, parameters) == ([], ["qor_coupled_parameters", "qor_unverified"])


def test_grouped_diagnosis_keeps_a_distinct_single_parameter_reference(ws, parameters):
    diagnosis = ws.qor["diagnoses"][0]
    diagnosis.pop("root_cause_code")
    _patched_intervention(ws)["param_patch"] = {_SCOPED: 1, "cts.max_fanout": 16}
    assert qor_hints(ws, parameters) == (_expected()[0], ["qor_coupled_parameters"])


@pytest.mark.parametrize(
    "value",
    (
        None,
        "/tmp/file",
        ["AREA 2"],
        {"value": 1},
        "run command",
        "AREA 2; exit",
        1e300,
        float("nan"),
    ),
)
def test_no_free_text_paths_or_malformed_scalars(ws, parameters, value):
    ws.qor["prescriptions"][0]["param_patch"] = {_STRATEGY: value}
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_hints_must_be_in_the_current_editable_catalog(ws, parameters):
    assert qor_hints(ws, {"records": []}) == ([], ["qor_unverified"])
    parameters["records"][0]["outputOnly"] = True
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_paths_and_command_text_never_leave_the_report(ws, parameters, tmp_path):
    private = str(tmp_path / "agent_priors.json")
    declared = {"path": private, "match_level": "exact", "active": True, "release_id": "release-x"}
    ws.qor["priors_source"] = declared
    ws.qor["prescriptions"][0]["cli_command"] = f"cat {private}"
    with (
        patch("os.open", wraps=os.open) as observed,
        patch("builtins.open", side_effect=AssertionError),
    ):
        assert qor_hints(ws, parameters) == _expected()
        assert private not in str(observed.call_args_list)
    declared["match_level"] = "mismatched"
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])
    declared.update(match_level="exact", active=False)
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_prior_report_cannot_smuggle_an_unknown_root_code(ws, parameters):
    ws.qor["prescriptions"][0]["root_cause_code"] = "../../private"
    del _patched_intervention(ws)["param_patch"]
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_qor_report_symlink_is_never_followed(ws, parameters, tmp_path):
    path = ws.path / "home/qor_report.json"
    other = path.rename(tmp_path / "untrusted.json")
    path.symlink_to(other)
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


@pytest.mark.parametrize(
    "change",
    (
        {"flow_steps": {"synthesis": "Success"}},
        {"workspace": "/some/other/workspace"},
        {"design": "other"},
        {"timestamp": "1983-12-01T00:00:00+00:00"},
    ),
)
def test_report_must_belong_to_this_run(ws, parameters, change):
    ws.qor.update(change)
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])


def test_stale_frozen_ledger_never_supplies_a_guard_or_values(ws, parameters):
    ws.snapshot["flow"]["run_id"] = "previous"
    ws.snapshot["qorSnapshotExtension"]["feasibility"]["status"] = "PHYSICAL_FAIL"
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])


def test_report_must_follow_last_observed_step_and_use_the_committed_ledger(ws, parameters):
    step = ws.steps[-1]
    step["resource_observation"]["finished_at"] = "2100-01-01T00:00:00+00:00"
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])
    for flow in (ws.flow, ws.snapshot["flow"]):
        flow["step_results_digest"] = results_digest(ws.steps)
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])


def test_generation_pointer_must_match_its_head(ws, parameters):
    step = ws.steps[-1]
    (ws.path / step["directory"] / ".generations/head.json").unlink()
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_same_states_are_insufficient_when_frozen_evidence_differs(ws, parameters):
    ext = ws.snapshot["qorSnapshotExtension"]
    original_knob = ext["diagnoses"][0]["interventions"][0]["parameterKnob"]
    ext["diagnoses"][0]["interventions"][0]["parameterKnob"] = _PADDING
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])
    ext["diagnoses"][0]["interventions"][0]["parameterKnob"] = original_knob
    ext["qphys"]["timing"]["value"] = 0
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])


def test_invalid_report_does_not_hide_committed_blocking_evidence(ws, parameters):
    ws.qor["diagnoses"] = [None]
    ext = ws.snapshot["qorSnapshotExtension"]
    ext["feasibility"]["gates"][0]["state"] = "failed"
    assert qor_hints(ws, parameters) == ([], ["gate_blocked", "qor_unverified"])


def test_contradictory_fresh_gate_is_explicit(ws, parameters):
    ws.qor["feasibility"]["gates"][0]["state"] = "failed"
    assert qor_hints(ws, parameters) == (
        [],
        ["gate_blocked", "evidence_conflict", "qor_stale"],
    )


@pytest.mark.parametrize(
    ("status", "guard"),
    (("PHYSICAL_FAIL", "gate_blocked"), ("UNKNOWN", "evidence_conflict")),
)
def test_status_guard_survives_even_without_a_detailed_failure(ws, parameters, status, guard):
    ws.qor["feasibility"].update(status=status, verdict=status)
    ws.snapshot["qorSnapshotExtension"] = build_qor_snapshot_extension(ws.qor, [])
    assert qor_hints(ws, parameters) == ([], [guard])


def test_partial_work_does_not_claim_a_gate_failure(ws, parameters):
    ws.qor["feasibility"].update(status="NOT_VERIFIED", verdict="NOT_VERIFIED")
    ws.qor["feasibility"]["gates"][-1].update(state="unavailable", availability="not_verified")
    ws.qor["scalar_summary"].update(status="NOT_RATED", score=None)
    ws.snapshot["qorSnapshotExtension"] = build_qor_snapshot_extension(ws.qor, [])
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_failed_advisory_is_not_a_blocker(ws, parameters):
    gates = ws.qor["feasibility"]["gates"]
    next(g for g in gates if not g["blocks_tapeout"])["state"] = "failed"
    ws.snapshot["qorSnapshotExtension"] = build_qor_snapshot_extension(ws.qor, [])
    assert qor_hints(ws, parameters) == _expected()


def test_legacy_single_diagnosis_without_cause_does_not_split_a_recipe(ws, parameters):
    ws.qor["prescriptions"][0]["param_patch"][_SCOPED] = 1
    ws.qor["diagnoses"][0].pop("root_cause_code")
    assert qor_hints(ws, parameters) == ([], ["qor_coupled_parameters", "qor_unverified"])


def test_conflicting_single_values_do_not_escape_as_independent_hints(ws, parameters):
    ws.qor["prescriptions"][0]["param_patch"] = {_STRATEGY: "AREA 1"}
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_inspection_requires_no_edit_or_provenance_warning(ws, parameters):
    ws.qor["prescriptions"][0]["param_patch"] = {}
    del _patched_intervention(ws)["param_patch"]
    assert qor_hints(ws, parameters) == ([], [])


@pytest.mark.parametrize("value", [True, -1, 1.5, "1"])
def test_invalid_scoped_integer_is_not_coerced(ws, parameters, value):
    rx = ws.qor["prescriptions"][0]
    rx.update(rerun_from_step="placement", param_patch={_SCOPED: value})
    del _patched_intervention(ws)["param_patch"]
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("route.RT.-enable_timing", "1"),
        ("floorplan.core_util", 0.45),
        ("cts.skew_bound", "private text"),
    ],
)
def test_report_cannot_restore_an_ineligible_or_free_text_option(ws, parameters, key, value):
    rx = ws.qor["prescriptions"][0]
    rx["param_patch"] = {key: value}
    del _patched_intervention(ws)["param_patch"]
    parameters["records"].append(
        {
            "key": key,
            "step": None,
            "firstAffected": "synthesis",
            "outputOnly": False,
            "current": value,
        }
    )
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_pass_without_mandatory_gates_cannot_supply_hints(ws, parameters):
    ws.qor["feasibility"]["gates"].pop(0)
    ws.snapshot["qorSnapshotExtension"] = build_qor_snapshot_extension(ws.qor, [])
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_unknown_projection_version_degrades_but_retains_committed_guard(ws, parameters):
    ext = ws.snapshot["qorSnapshotExtension"]
    ext["schemaVersion"] = 999
    assert qor_hints(ws, parameters) == ([], ["qor_stale"])
    ext["feasibility"]["gates"][0]["state"] = "failed"
    assert "gate_blocked" in qor_hints(ws, parameters)[1]


@pytest.mark.parametrize(
    "change",
    [
        {"firstAffected": None},
        {"firstAffected": "routing"},
        {"step": "placement"},
        {"support": {"native": "unsupported"}},
        {"support": {"recommendable": False}},
        {"status": "not_run"},
        {"status": "unknown"},
        {"status": "drift"},
        {"status": "conflict"},
    ],
)
def test_unresolved_parameter_or_invalid_first_reader_cannot_supply_a_hint(ws, parameters, change):
    parameters["records"][0].update(change)
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_ambiguous_catalog_row_cannot_supply_a_hint(ws, parameters):
    parameters["records"].append(dict(parameters["records"][0]))
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_unscoped_catalog_entry_cannot_bypass_registered_step_scope(ws, parameters):
    rx = ws.qor["prescriptions"][0]
    rx.update(rerun_from_step="placement", param_patch={_PADDING: 0})
    del _patched_intervention(ws)["param_patch"]
    parameters["records"][1].update(key=_PADDING, step=None)
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_rerun_start_after_the_first_reader_cannot_supply_a_hint(ws, parameters):
    rx = ws.qor["prescriptions"][0]
    rx.update(rerun_from_step="sta")
    intervention = _patched_intervention(ws)
    intervention["rerun_from_step"] = "sta"
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


@pytest.mark.parametrize("finish", [None, 0, float("nan")])
def test_incomplete_run_metadata_cannot_supply_a_hint(ws, parameters, finish):
    ws.run_meta["finished_at"] = finish
    assert qor_hints(ws, parameters) == ([], ["qor_unverified"])


def test_history_guard_does_not_validate_or_load_a_recipe(ws):
    with (
        patch("chipcompiler.analysis.quality.tuning.qor._generation", side_effect=AssertionError),
        patch(
            "chipcompiler.analysis.quality.tuning.qor._same_projection", side_effect=AssertionError
        ),
        patch("chipcompiler.analysis.quality.tuning.qor._references", side_effect=AssertionError),
    ):
        assert qor_hints(ws, {}) == ([], [])


@pytest.mark.parametrize(
    ("status", "guards"),
    [
        ("PHYSICAL_FAIL", ["gate_blocked"]),
        ("UNKNOWN", ["evidence_conflict"]),
        ("NOT_VERIFIED", []),
    ],
)
def test_history_guard_preserves_gate_status_and_partial_work(ws, status, guards):
    ws.qor["feasibility"].update(status=status, verdict=status)
    ws.snapshot["qorSnapshotExtension"] = build_qor_snapshot_extension(ws.qor, [])
    assert qor_hints(ws, {}) == ([], guards)


def test_history_guard_still_checks_contradictory_current_measurements(ws):
    ws.qor["feasibility"]["gates"][0]["state"] = "failed"
    assert qor_hints(ws, {}) == (
        [],
        ["gate_blocked", "evidence_conflict", "qor_stale"],
    )


def test_history_guard_recovers_failures_from_snapshot_when_report_is_invalid(ws):
    ws.qor["diagnoses"] = [None]
    snapshot = ws.snapshot["qorSnapshotExtension"]
    snapshot["feasibility"]["gates"][0]["state"] = "failed"
    assert qor_hints(ws, {}) == ([], ["gate_blocked", "qor_unverified"])
