"""CLI operations and Native moves share a single route history."""

import hashlib
import json
from functools import partial

import pytest

from chipcompiler.engine.workspace.edit import mutate, query
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError


def add_wire():
    return {
        "schema_version": 1,
        "units": "um",
        "ops": [
            {
                "op": "add_wire",
                "domain": "net",
                "net": "signal",
                "layer": "M1",
                "points": [[1.25, 7], [5, 7]],
            }
        ],
    }


def test_verify_apply_query_and_undo(route_case, edit_workspace):
    _, source, _, layout, _ = route_case()
    layout.write_bytes(b"no readable DEF")
    original = source.read_bytes()
    patch = add_wire()
    check = query(edit_workspace, "routing", patch=patch, action="verify")
    assert check["dry_run"] and check["applied_count"] == 1
    assert source.read_bytes() == original
    assert layout.read_bytes() == b"no readable DEF"
    apply = partial(
        mutate,
        edit_workspace,
        "routing",
        action="apply",
        patch=patch,
        expected_revision=1,
        command_id="wire1",
    )
    receipt = apply()
    assert receipt == apply()
    assert receipt["workspace_revision"] == 2
    assert receipt["modified_nets"] == ["signal"]
    with pytest.raises(WorkspaceLifecycleError, match="Expected revision"):
        apply(command_id="wire2")
    view = query(edit_workspace, "routing", net="signal")
    assert view["workspace_revision"] == 2
    (segment,) = [s for s in view["shapes"] if s["points"] == [[1250, 7000], [5000, 7000]]]
    assert segment["kind"] == "wire"
    assert view["ops"][0]["patch"]["units"] == "dbu"
    mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() == original


@pytest.fixture
def joining_route(route_case, route_database):
    publish, source, staged, _, request = route_case(dx=500)
    # Only the translated segment reaches this second segment on the same net.
    segment = {**add_wire()["ops"][0], "points": [[4500, 1000], [5500, 1000]]}
    for path, key in ((source, "source_sha256"), (staged, "staged_sha256")):
        database = route_database.open_binary(path)
        database.apply_route_patch([segment])
        database.write_binary(path, codec="none")
        request[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return publish, source, staged, request


def test_undo_new_contact_without_allowing_disconnecting_edits(joining_route, edit_workspace):
    publish, source, staged, request = joining_route
    original = source.read_bytes()
    receipt = publish()
    assert receipt["applied_count"] == 1

    # A fresh edit cannot break the new contact. Undo can restore the saved gap.
    staged.with_name("routes-8.edb").write_bytes(original)
    request.update(
        command_id=8, source_sha256=receipt["sha256"], staged_sha256=request["source_sha256"]
    )
    with pytest.raises(RuntimeError, match="disconnect"):
        publish(command_id="bridge-1:8", expected_revision=2)

    result = mutate(edit_workspace, "routing", action="undo", expected_revision=2)
    assert result["applied_count"] == 1
    assert source.read_bytes() == original


def test_reset_across_native_and_cli(joining_route, edit_workspace):
    publish, source, *_ = joining_route
    original = source.read_bytes()
    publish()
    mutate(edit_workspace, "routing", action="apply", patch=add_wire())
    result = mutate(edit_workspace, "routing", action="reset")
    assert result["applied_count"] == 2
    assert source.read_bytes() == original
    assert not list(source.parent.glob("route-before-*"))


def test_reject_partial_patch_and_forged_history(route_case, edit_workspace):
    _, source, *_ = route_case()
    original = source.read_bytes()
    bad = add_wire()
    bad["ops"].append({"op": "remove_wire", "domain": "net", "target": {"net": "protected"}})
    with pytest.raises(RuntimeError):
        mutate(edit_workspace, "routing", action="apply", patch=bad)
    assert source.read_bytes() == original
    mutate(edit_workspace, "routing", action="apply", patch=add_wire())
    current = source.read_bytes()
    path = source.with_name("route-history.json")
    history = json.loads(path.read_text())
    history["ops"][0]["patch"]["ops"][0]["points"][0][0] += 1
    path.write_text(json.dumps(history))
    with pytest.raises(RuntimeError):
        mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() == current


def test_no_commit_remains_invalid_after_recovery(route_case, edit_workspace):
    _, source, *_ = route_case()
    original = source.read_bytes()
    result = mutate(
        edit_workspace, "routing", action="apply", patch=add_wire(), commit_step_output=False
    )
    assert result["invalidated_steps"][0] == "routing"
    mutate(edit_workspace, "routing", action="reset")
    assert source.read_bytes() == original
    steps = json.loads((edit_workspace / "home/flow.json").read_text())["steps"]
    assert next(s["state"] for s in steps if s["name"] == "routing") == "Unstart"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"dbu_per_micron": 2000}, "DBU per micron"),
        ({"ops": []}, "Empty route patch"),
        ({"ops": [{**add_wire()["ops"][0], "points": [[1, 1], [1, 1.0001]]}]}, "nonzero"),
    ],
)
def test_verify_rejects_invalid_conversion(route_case, edit_workspace, change, message):
    _, source, *_ = route_case()
    original = source.read_bytes()
    with pytest.raises(RuntimeError, match=message):
        query(edit_workspace, "routing", action="verify", patch={**add_wire(), **change})
    assert source.read_bytes() == original


def test_checkpoint_with_forged_removal_requires_workspace_receipt(
    route_case, edit_workspace, route_database
):
    _, source, *_ = route_case()
    patch = {
        "schema_version": 1,
        "units": "dbu",
        "ops": [{"op": "remove_wire", "domain": "net", "target": {"net": "signal"}}],
    }
    mutate(edit_workspace, "routing", action="apply", patch=patch)
    current = source.read_bytes()
    checkpoint = source.with_name("route-before-1.edb")
    db = route_database.open_binary(checkpoint)
    db.apply_route_patch(
        [{"op": "move_wire", "domain": "net", "target": {"net": "signal"}, "dx": 40, "dy": 0}]
    )
    db.write_binary(checkpoint, codec="none")
    ledger = source.with_name("route-history.json")
    record = json.loads(ledger.read_bytes())
    record["ops"][0]["before"] = hashlib.sha256(checkpoint.read_bytes()).hexdigest()
    ledger.write_text(json.dumps(record))
    with pytest.raises(WorkspaceLifecycleError, match="different input"):
        mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() == current


def test_native_undo_rejects_forged_checkpoint(route_case, edit_workspace):
    publish, source, staged, *_ = route_case(dx=25000)
    forged = staged.read_bytes()
    publish, source, *_ = route_case(dx=200)
    publish()
    current = source.read_bytes()
    source.with_name("route-before-1.edb").write_bytes(forged)
    ledger = source.with_name("route-history.json")
    record = json.loads(ledger.read_bytes())
    record["ops"][0]["before"] = hashlib.sha256(forged).hexdigest()
    ledger.write_text(json.dumps(record))
    with pytest.raises(WorkspaceLifecycleError, match="different input"):
        mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() == current


def test_cli_removal_then_native_translation(route_case, edit_workspace, route_database):
    _, source, staged, _, request = route_case()
    original = source.read_bytes()
    patch = {
        "schema_version": 1,
        "units": "dbu",
        "ops": [{"op": "remove_wire", "domain": "net", "target": {"net": "signal"}}],
    }
    mutate(edit_workspace, "routing", action="apply", patch=patch)
    database = route_database.open_binary(source)
    database.apply_route_patch(
        [{"op": "move_wire", "domain": "pdn", "target": {"net": "VDD"}, "dx": 100, "dy": 0}]
    )
    database.write_binary(staged, codec="none")
    request.update(
        source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        staged_sha256=hashlib.sha256(staged.read_bytes()).hexdigest(),
    )
    from chipcompiler.engine.workspace.edit.routes import publish_routes

    publish_routes(edit_workspace, "routing", request, expected_revision=2, command_id="bridge-1:7")
    mutate(edit_workspace, "routing", action="reset")
    assert source.read_bytes() == original


@pytest.mark.parametrize("inspect", [True, False])
def test_read_recovers_abandoned_publication(route_case, edit_workspace, inspect):
    import subprocess
    import sys

    from chipcompiler.engine.workspace.edit import history_text

    _, source, *_ = route_case()
    original = source.read_bytes()
    subprocess.run(
        [
            sys.executable,
            "-c",
            """import os, sys
from pathlib import Path
from chipcompiler.data.workspace.transaction import WorkspaceFileTransaction
source = Path(sys.argv[2])
transaction = WorkspaceFileTransaction.begin(sys.argv[1], [source])
source.write_bytes(b"incomplete")
os._exit(0)
""",
            str(edit_workspace),
            str(source),
        ],
        check=True,
    )
    assert source.read_bytes() == b"incomplete"
    if inspect:
        view = query(edit_workspace, "routing")
    else:
        view = json.loads(history_text(edit_workspace, "routing", "json"))
    assert view["sha256"] == hashlib.sha256(original).hexdigest()
    assert source.read_bytes() == original


def test_missing_receipt_blocks_restore(route_case, edit_workspace):
    publish, source, *_ = route_case(dx=200)
    publish()
    current = source.read_bytes()
    (edit_workspace / "home/workspace-commands.json").unlink()
    with pytest.raises(WorkspaceLifecycleError, match="Missing route history receipt"):
        mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() == current


@pytest.mark.parametrize("extra", [{"new_width": 200}, {"new_points": [[0, 0], [0, 300]]}])
def test_wire_resize_has_one_geometry_source(extra):
    from chipcompiler.engine.workspace.edit.patch import validate_patch

    op = {
        "op": "resize_wire",
        "domain": "pdn",
        "target": {"net": "VDD"},
        "new_bbox": [1, 1, 301, 301],
        **extra,
    }
    with pytest.raises(ValueError, match="new_bbox cannot be combined"):
        validate_patch({"schema_version": 1, "units": "dbu", "ops": [op]}, "routing")


def test_fork_uses_edited_snapshot_as_new_baseline(route_case, edit_workspace, tmp_path):
    from chipcompiler.engine.workspace.derive import publish_copied_workspace

    publish, source, *_ = route_case(dx=200)
    publish()
    edited = source.read_bytes()
    for name in ("checklist", "qor"):
        (edit_workspace / f"home/route-stale-{name}-1.json").write_text("{}")
    stale = source.parents[1] / "route-stale-analysis-1"
    stale.mkdir(exist_ok=True)
    target = tmp_path / "fork"
    publish_copied_workspace(
        edit_workspace,
        target,
        command_spec={},
        hardlink_top_dirs=frozenset({source.parents[1].name}),
    )
    child = target / source.relative_to(edit_workspace)
    assert child.read_bytes() == edited
    assert not list(target.glob("home/route-stale-*"))
    assert not (child.parents[1] / stale.name).exists()
    assert not child.with_name("route-history.json").exists()
    assert not list(child.parent.glob("route-before-*.edb"))
    assert query(target, "routing")["ops"] == []
    mutate(target, "routing", action="apply", patch=add_wire())
    assert child.read_bytes() != edited and source.read_bytes() == edited
    mutate(target, "routing", action="undo")
    assert child.read_bytes() == edited
    assert not list(target.glob("home/route-stale-*"))
    assert not (child.parents[1] / stale.name).exists()
    mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() != edited and child.read_bytes() == edited


def test_user_command_cannot_collide_with_route_checkpoint(route_case, edit_workspace):
    _, source, *_ = route_case()
    original = source.read_bytes()
    mutate(
        edit_workspace,
        "routing",
        action="apply",
        patch=add_wire(),
        command_id="route-checkpoint:routing:1",
    )
    ledger = json.loads((edit_workspace / "home/workspace-commands.json").read_text())
    assert "route-checkpoint:routing:1" in ledger["commands"]
    assert (
        ledger["routeCheckpoints"]["routing"]["sha256"]
        == hashlib.sha256(source.read_bytes()).hexdigest()
    )
    source.with_name("route-history.json").unlink()
    with pytest.raises(WorkspaceLifecycleError, match="Missing route history"):
        query(edit_workspace, "routing")
    assert original != source.read_bytes()


def test_same_bytes_after_new_step_attempt_start_fresh_history(route_case, edit_workspace):
    from dataclasses import replace

    from chipcompiler.data.handshake import (
        DesignFiles,
        HandshakeError,
        ResponseStatus,
        StepInputs,
        StepRequest,
        load_response,
        write_request,
        write_response,
    )
    from test.flow_fixture import publish_response

    publish, source, *_ = route_case(dx=200)
    folder = source.parents[1]
    publish_response(edit_workspace, folder.name)
    publish()
    response = load_response(folder)
    assert response is not None
    source.with_name("route-history.json").unlink()
    source.with_name("route-before-1.edb").unlink()
    with pytest.raises(WorkspaceLifecycleError, match="Missing route history"):
        query(edit_workspace, "routing")
    request = StepRequest(
        workspace_directory=edit_workspace,
        step="routing",
        tool="ecc",
        step_directory=folder.name,
        attempt_id="second-run",
        inputs=StepInputs(),
        design_source=None,
        upstream={},
        final_step=False,
        layout_image=False,
    )
    fresh = replace(response, attempt_id=request.attempt_id, design=DesignFiles(db=source))
    write_response(folder, fresh)
    with pytest.raises(HandshakeError, match="req.json"):
        query(edit_workspace, "routing")
    write_request(request)
    for rejected in (
        replace(fresh, status=ResponseStatus.FAILED),
        replace(fresh, attempt_id="unknown"),
        replace(fresh, step="filler"),
        replace(fresh, tool="other"),
        replace(fresh, design=DesignFiles(db=folder / "other.edb")),
    ):
        write_response(folder, rejected)
        with pytest.raises(WorkspaceLifecycleError, match="Missing route history"):
            query(edit_workspace, "routing")
    write_response(folder, fresh)
    assert query(edit_workspace, "routing")["ops"] == []
    original = source.read_bytes()
    mutate(edit_workspace, "routing", action="apply", patch=add_wire())
    mutate(edit_workspace, "routing", action="undo")
    assert source.read_bytes() == original
