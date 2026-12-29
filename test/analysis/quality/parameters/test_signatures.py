"""Only measured, comparable prefixes may strengthen an estimate."""

import json

import pytest

from chipcompiler.analysis.quality.parameters import inspect_parameters, parameter_snapshot
from chipcompiler.data.config_params.scope import STEP_SCOPED_CONFIG
from chipcompiler.data.types import StateEnum


def test_preview_matches_a_measured_sibling_without_changing_history(parameter_workspace):
    key = "timing_opt.hold_margin"
    before = parameter_workspace()
    after = parameter_workspace("sibling", explicit={key: 0.14})
    observed, report = inspect_parameters(before, [f"{key}=0.14"])
    actual, details = inspect_parameters(after, details=False)
    assert not details and not actual.preview_by_step
    assert observed.values[key] == 0.09 and actual.values[key] == 0.14
    assert observed.by_step == parameter_snapshot(before).by_step
    assert observed.preview_by_step == actual.by_step
    assert set(observed.by_step) == {s["name"] for s in before.steps}
    for step, digest in observed.by_step.items():
        assert (digest == actual.by_step[step]) == (step in report["preview"]["retained"])
    assert before.unchanged() and after.unchanged()


def test_shared_config_is_counted_from_first_reader(parameter_workspace):
    a = parameter_workspace()
    b = parameter_workspace("sibling", explicit={"route.bottom_layer": "M3"})
    before, after = parameter_snapshot(a), parameter_snapshot(b)
    assert before.by_step["synthesis"] == after.by_step["synthesis"]
    assert before.by_step["pre_floorplan"] != after.by_step["pre_floorplan"]
    assert before.by_step["routing"] != after.by_step["routing"]


@pytest.mark.parametrize("state", [StateEnum.Unstart, StateEnum.Imcomplete])
def test_first_pending_step_cannot_borrow_later_observations(parameter_workspace, state):
    ws = parameter_workspace()
    ws.steps[3]["state"] = state.value
    snapshot, _ = inspect_parameters(ws, ["floorplan.core_util=0.43"])
    expected = [step["name"] for step in ws.steps[:3]]
    assert list(snapshot.by_step) == list(snapshot.preview_by_step) == expected


def test_invalid_or_missing_inputs_cannot_generate_strong_evidence(parameter_workspace):
    ws = parameter_workspace()
    (ws.path / "custom_timing_optimization/params.json").unlink()
    snapshot, report = inspect_parameters(ws, ["floorplan.core_util=2"])
    assert not snapshot.complete and not report["preview"]["valid"]
    assert list(snapshot.by_step) == [s["name"] for s in ws.steps[:3]]
    assert snapshot.preview_by_step == {}


def test_unverified_placement_only_keeps_earlier_evidence(parameter_workspace):
    ws = parameter_workspace(placement_resolver=lambda *_: {})
    snapshot, report = inspect_parameters(ws, ["placement:place.target_density=0.59"])
    assert report["preview"]["valid"]
    assert list(snapshot.preview_by_step) == [s["name"] for s in ws.steps[:2]]


def test_profile_can_resolve_multiple_generated_changes(parameter_workspace):
    key = "placement:place.target_density"
    sibling = parameter_workspace("sibling", explicit={key: 0.6, "placement:place.num_threads": 7})
    generated = json.loads((sibling.path / "custom_placement/params.json").read_text())["config"]
    # The pure profile returns booleans for some switches stored as integers.
    generated[STEP_SCOPED_CONFIG]["auto_adjust_bins"] = bool(
        generated[STEP_SCOPED_CONFIG]["auto_adjust_bins"]
    )
    ws = parameter_workspace(placement_resolver=lambda *_: generated[STEP_SCOPED_CONFIG])
    snapshot, report = inspect_parameters(ws, [f"{key}=0.6"])
    assert report["preview"]["valid"]
    assert snapshot.preview_by_step == parameter_snapshot(sibling).by_step
    assert snapshot.values[key] != 0.6
