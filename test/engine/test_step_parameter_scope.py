"""Engine parameter edits: step scope, flow membership and invalidation start."""

from copy import deepcopy
from pathlib import Path

import pytest

from chipcompiler.engine import (
    EngineFlow,
    WorkspaceLifecycleError,
    apply_workspace_parameters,
    create_workspace_from_spec,
    update_workspace_from_spec,
    update_workspace_step_configuration,
)
from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.params import lookup_schema, workspace_param_value
from test.engine.workspace_fixture import workspace_spec_fixture


def _workspace(tmp_path, pdk_factory):
    """A committed rtl2gds workspace whose steps all ran successfully."""
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(pdk_factory(tmp_path / "pdk"))
    workspace = create_workspace_from_spec(tmp_path / "workspace", spec, bindings, "create-1")
    _mark_flow_successful(workspace)
    return workspace, bindings


def _mark_flow_successful(workspace) -> None:
    flow = EngineFlow(workspace)
    steps = flow.workspace.flow.steps()
    for step in steps:
        step["state"] = "Success"
    assert flow.save()
    initial = read_engineering_snapshot(workspace)
    create_engineering_snapshot(
        workspace,
        workspace_id=initial["workspaceId"],
        workspace_revision=initial["workspaceRevision"],
    )


def _states_from(workspace, first: str) -> dict[str, str]:
    """The state every flow step must have once *first* and its suffix are invalidated."""
    names = [step["name"] for step in workspace.flow.steps()]
    start = names.index(first)
    return {name: "Success" if index < start else "Unstart" for index, name in enumerate(names)}


def _states(workspace) -> dict[str, str]:
    return {step["name"]: step["state"] for step in workspace.flow.steps()}


def test_a_routing_layer_edited_at_routing_invalidates_from_pre_floorplan(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, _ = _workspace(tmp_path, minimal_ics55_pdk_factory)

    updated = update_workspace_step_configuration(
        workspace.directory, 1, "routing", {"route.top_layer": "MET6"}, "top-layer-1"
    )

    # iFP is the first reader of route.top_layer.
    expected = _states_from(workspace, "pre_floorplan")
    assert _states(updated) == expected
    snapshot_steps = read_engineering_snapshot(updated)["flow"]["steps"]
    assert {step["name"]: step["state"] for step in snapshot_steps} == expected


def test_switching_macro_engines_invalidates_from_pre_floorplan(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, _ = _workspace(tmp_path, minimal_ics55_pdk_factory)
    expected = _states_from(workspace, "pre_floorplan")

    updated = apply_workspace_parameters(
        workspace.directory, 1, {"macro.engine": "placeopt"}, (), step_id="macro_placement"
    )
    assert _states(updated) == expected

    _mark_flow_successful(updated)
    restored = apply_workspace_parameters(
        workspace.directory, 2, {"macro.engine": "ifp"}, (), step_id="pre_floorplan"
    )
    assert _states(restored) == expected


def test_placement_seed_invalidates_placement_and_keeps_macro_seed(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, _ = _workspace(tmp_path, minimal_ics55_pdk_factory)
    schema = lookup_schema("place.random_seed")
    assert schema is not None
    baseline = workspace_param_value(workspace, schema, step="macro_placement")

    updated = apply_workspace_parameters(
        workspace.directory, 1, {"placement:place.random_seed": 42}, ()
    )

    assert _states(updated) == _states_from(workspace, "placement")
    assert {
        step: workspace_param_value(updated, schema, step=step)
        for step in ("macro_placement", "placement")
    } == {"macro_placement": baseline, "placement": 42}


def test_hold_margin_edited_at_routing_invalidates_from_placement(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, _ = _workspace(tmp_path, minimal_ics55_pdk_factory)
    updated = apply_workspace_parameters(
        workspace.directory, 1, {"timing_opt.hold_margin": 0.2}, (), step_id="routing"
    )

    # Placement is the first reader of optimization.json.
    assert _states(updated) == _states_from(workspace, "placement")


@pytest.mark.parametrize(
    "edit",
    [
        lambda directory: apply_workspace_parameters(
            directory, 1, {"cts:place.target_density": 0.6}, ()
        ),
        lambda directory: apply_workspace_parameters(
            directory, 1, {"place.target_density": 0.6}, (), step_id="cts"
        ),
        lambda directory: update_workspace_step_configuration(
            directory, 1, "cts", {"place.target_density": 0.6}
        ),
    ],
    ids=["qualified", "step_id", "step_configuration"],
)
def test_target_density_is_not_editable_at_cts(tmp_path, minimal_ics55_pdk_factory, edit) -> None:
    workspace, _ = _workspace(tmp_path, minimal_ics55_pdk_factory)
    before = (Path(workspace.directory) / "home" / "params.toml").read_bytes()

    with pytest.raises(WorkspaceLifecycleError) as error:
        edit(workspace.directory)

    assert error.value.code == "parameter_not_applicable"
    assert (Path(workspace.directory) / "home" / "params.toml").read_bytes() == before


def test_every_step_value_of_a_batch_must_name_a_step_of_the_flow(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    spec, bindings = workspace_spec_fixture()
    spec["flow"] = {"flowId": "syn_sta"}
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    workspace = create_workspace_from_spec(tmp_path / "workspace", spec, bindings, "create-1")
    before = (Path(workspace.directory) / "home" / "params.toml").read_bytes()

    with pytest.raises(WorkspaceLifecycleError) as error:
        apply_workspace_parameters(
            workspace.directory,
            1,
            {"design.frequency_mhz": 200, "placement:place.target_density": 0.6},
            (),
        )

    assert error.value.code == "unknown_flow_step"
    assert (Path(workspace.directory) / "home" / "params.toml").read_bytes() == before


def test_a_rebuild_carries_step_values_into_a_flow_that_keeps_their_step(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, bindings = _workspace(tmp_path, minimal_ics55_pdk_factory)
    apply_workspace_parameters(workspace.directory, 1, {"placement:place.target_density": 0.6}, ())
    spec, _ = workspace_spec_fixture()
    spec = deepcopy(spec)
    spec["design"]["clockPort"] = "clock"

    updated = update_workspace_from_spec(workspace.directory, 2, spec, bindings, "carry-1")

    assert updated.workspace.parameters.data["step_params"] == {
        "placement": {"place.target_density": 0.6}
    }


def test_a_rebuild_rejects_step_values_whose_step_leaves_the_flow(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, bindings = _workspace(tmp_path, minimal_ics55_pdk_factory)
    apply_workspace_parameters(workspace.directory, 1, {"placement:place.target_density": 0.6}, ())
    spec, _ = workspace_spec_fixture()
    spec = deepcopy(spec)
    spec["flow"] = {"flowId": "syn_sta"}

    with pytest.raises(WorkspaceLifecycleError) as error:
        update_workspace_from_spec(workspace.directory, 2, spec, bindings, "carry-1")

    assert (error.value.code, error.value.details) == (
        "workspace_spec_invalid",
        {"issues": ["placement:place.target_density: step placement is not in the new flow"]},
    )


def test_the_configuration_projection_carries_each_step_value(
    tmp_path, minimal_ics55_pdk_factory
) -> None:
    workspace, _bindings = _workspace(tmp_path, minimal_ics55_pdk_factory)
    revision = read_engineering_snapshot(workspace)["workspaceRevision"]

    updated = apply_workspace_parameters(
        workspace.directory, revision, {"placement:place.target_density": 0.71}, ()
    )

    parameters = read_engineering_snapshot(updated)["workspaceSpec"]["parameters"]
    baseline = workspace_param_value(updated, lookup_schema("place.target_density"))
    assert {
        key: parameters.get(key)
        for key in ("place.target_density", "placement:place.target_density")
    } == {"place.target_density": baseline, "placement:place.target_density": 0.71}


@pytest.mark.parametrize(
    ("sets", "unsets", "step_id", "code"),
    [
        # A step prefix on a workspace-wide parameter.
        ({"macro_placement:macro.placements": []}, (), None, "parameter_not_applicable"),
        # A qualified key outside the selected step.
        (
            {"macro_placement:place.random_seed": 42},
            (),
            "placement",
            "parameter_not_applicable",
        ),
        # Two spellings of one stored value.
        (
            {"placement:place.target_density": 0.71},
            ("place.target_density",),
            "placement",
            "conflicting_parameter_patch",
        ),
    ],
)
def test_a_batch_rejects_edits_its_scope_does_not_allow(
    tmp_path, minimal_ics55_pdk_factory, sets, unsets, step_id, code
) -> None:
    workspace, _bindings = _workspace(tmp_path, minimal_ics55_pdk_factory)
    before = read_engineering_snapshot(workspace)

    with pytest.raises(WorkspaceLifecycleError) as error:
        apply_workspace_parameters(
            workspace.directory, before["workspaceRevision"], sets, unsets, step_id=step_id
        )

    assert error.value.code == code
    assert read_engineering_snapshot(workspace) == before
