from types import SimpleNamespace

import pytest

from chipcompiler.engine import EngineFlow, apply_workspace_parameters
from chipcompiler.engine.snapshot.projections import collect_workspace_projections
from chipcompiler.engine.snapshot.store import (
    commit_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.engine.workspace.edit import mutate
from chipcompiler.engine.workspace.lifecycle import read_committed_workspace


@pytest.mark.parametrize("has_named_image", [False, True])
def test_projects_eccdb_layout_artifacts(tmp_path, has_named_image):
    step = "pre_floorplan"
    directory = "02_pre_floorplan_ecc"
    output = tmp_path / directory / "output"
    output.mkdir(parents=True)
    (output / "design.edb").touch()
    (output / "thumbnail.png").touch()
    named_image = f"gcd_{step}.png"
    if has_named_image:
        (output / named_image).touch()
    workspace = SimpleNamespace(
        directory=tmp_path,
        design=SimpleNamespace(name="gcd"),
        flow=SimpleNamespace(
            data={
                "steps": [{"name": step, "tool": "ecc", "state": "Success", "directory": directory}]
            }
        ),
    )

    artifacts = collect_workspace_projections(workspace, "default")["artifacts"]

    assert {
        (artifact["kind"], artifact["availability"], artifact["reference"], artifact["stepId"])
        for artifact in artifacts
        if artifact["kind"].startswith("layout_")
    } == {
        (
            "layout_image",
            "available",
            f"{directory}/output/{named_image if has_named_image else 'thumbnail.png'}",
            step,
        ),
        ("layout_geometry", "available", f"{directory}/output/design.edb", step),
    }


@pytest.mark.parametrize("action", ["undo", "reset"])
def test_eccdb_route_restore_keeps_upstream_artifacts_stale(route_case, edit_workspace, action):
    publish, source, *_ = route_case(dx=300)
    workspace = read_committed_workspace(edit_workspace)
    cts = workspace.flow.get_step("cts")
    assert cts is not None
    output = edit_workspace / cts["directory"] / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / "design.edb").write_bytes(source.read_bytes())
    publish()
    updated = apply_workspace_parameters(
        edit_workspace, 2, {"cts.skew_bound": "0.10"}, (), command_id="update-cts"
    )
    before = read_engineering_snapshot(updated)
    pending = before["stalePredecessor"]["invalidatedStepIds"]
    assert pending[0] == "cts" and "routing" in pending

    def geometry(snapshot):
        return {
            entry["stepId"]: entry["availability"]
            for entry in snapshot["artifacts"]
            if entry["kind"] == "layout_geometry" and entry["stepId"] in ("cts", "routing")
        }

    mutate(edit_workspace, "routing", action=action, expected_revision=3)
    restored = read_committed_workspace(edit_workspace)
    after = read_engineering_snapshot(restored)
    assert geometry(after) == {"cts": "stale", "routing": "stale"}
    assert after["stalePredecessor"] == before["stalePredecessor"]

    # Publishing CTS again must clear only its own stale mark.
    flow = EngineFlow(restored)
    cts = restored.flow.get_step("cts")
    assert cts is not None and cts["state"] == "Unstart"
    cts["state"] = "Success"
    assert flow.save()
    committed = commit_engineering_snapshot(
        restored, workspace_id=after["workspaceId"], cause="flow_step.success"
    )
    assert geometry(committed) == {"cts": "available", "routing": "stale"}
    assert committed["stalePredecessor"]["invalidatedStepIds"] == pending[1:]
