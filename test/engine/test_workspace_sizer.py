"""Mode-specific PlaceOpt model checks precede all workspace saves and invalidation."""

from pathlib import Path

import pytest

from chipcompiler.engine import (
    WorkspaceLifecycleError,
    apply_workspace_parameters,
    create_workspace_from_spec,
    update_workspace_configuration,
    update_workspace_step_configuration,
)
from chipcompiler.engine.snapshot.store import read_engineering_snapshot
from test.engine.workspace_fixture import workspace_spec_fixture


@pytest.mark.parametrize("entry", ["apply", "configuration", "step"])
def test_invalid_placeopt_rc_is_atomic_across_workspace_edits(
    tmp_path, minimal_ics55_pdk_factory, entry
):
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    ws = create_workspace_from_spec(tmp_path / "workspace", spec, bindings, "create-1")
    initial = read_engineering_snapshot(ws)
    root = Path(ws.directory)
    assert ws.config["placeopt"] == root / "config/placement.json"
    assert ws.config["optimization"] == root / "config/optimization.json"
    before = {
        path: path.read_bytes()
        for path in (
            root / "home/params.toml",
            root / "home/flow.json",
            root / "home/engineering-snapshot.json",
            ws.config["placeopt"],
            ws.config["optimization"],
        )
    }
    revision = initial["workspaceRevision"]
    patch = {
        "timing_opt.hold_margin": 0.052,
        "timing_opt.setup_global_routing_rc": {
            "corner": "max",
            "layers": {"M1": {"capacitance_pf_per_um": -1, "resistance_ohm_per_um": 0.23}},
        },
    }
    with pytest.raises(WorkspaceLifecycleError, match="capacitance") as error:
        if entry == "apply":
            apply_workspace_parameters(root, revision, patch, ())
        elif entry == "configuration":
            update_workspace_configuration(root, revision, {"parameters": patch}, bindings)
        else:
            update_workspace_step_configuration(root, revision, "routing", patch)
    assert error.value.code == "invalid_parameter"
    assert all(path.read_bytes() == raw for path, raw in before.items())


def test_hold_mode_and_model_can_be_supplied_in_the_same_edit(tmp_path, minimal_ics55_pdk_factory):
    spec, bindings = workspace_spec_fixture()
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    ws = create_workspace_from_spec(tmp_path / "workspace", spec, bindings, "create-1")
    revision = read_engineering_snapshot(ws)["workspaceRevision"]
    patch = {
        "timing_opt.hold_rc_mode": "placement",
        "timing_opt.placement_wire_capacitance_pf_per_um": 0.00025,
        "timing_opt.placement_wire_resistance_ohm_per_um": 0.154,
        "timing_opt.placement_wire_rc_corner": "MIN/test",
    }
    changed = apply_workspace_parameters(ws.directory, revision, patch, ())
    snapshot = read_engineering_snapshot(changed)
    assert snapshot["workspaceRevision"] == revision + 1
    for key, value in patch.items():
        assert snapshot["workspaceSpec"]["parameters"][key] == value
