"""Native route snapshot publication, including real worker and recovery paths."""

import gzip
import hashlib
import json
from functools import partial

import pytest

from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot,
)
from chipcompiler.engine.workspace.edit import routes, worker
from chipcompiler.engine.workspace.edit.worker import run_worker
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    read_committed_workspace,
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def route_case(edit_workspace, tmp_path, monkeypatch):
    native = pytest.importorskip("ecc_tools_bin.ecc_py")
    if not hasattr(native, "eccdb"):
        pytest.skip("requires ECCDB")
    monkeypatch.setattr(worker, "run_worker", run_worker)
    workspace = read_committed_workspace(edit_workspace)
    current = read_engineering_snapshot(workspace)
    create_engineering_snapshot(
        workspace, workspace_id=current["workspaceId"], workspace_revision=1
    )
    lef = tmp_path / "route.lef"
    lef.write_text("""VERSION 5.8 ;
UNITS DATABASE MICRONS 1000 ; END UNITS
LAYER M1
 TYPE ROUTING ;
 DIRECTION HORIZONTAL ;
 PITCH 0.2 ;
 WIDTH 0.1 ;
END M1
END LIBRARY
""")
    design = tmp_path / "route.def"

    def write(path, dx=0, name="gcd", protected=0, pdn=0, resize=0):
        design.write_text(f"""VERSION 5.8 ;
DESIGN {name} ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 20000 20000 ) ;
COMPONENTS 0 ;
END COMPONENTS
NETS 2 ;
- signal + ROUTED M1 ( {1000 + dx} 1000 ) ( {4000 + dx + resize} 1000 ) ;
- protected + FIXED M1 ( {1000 + protected} 3000 ) ( {4000 + protected} 3000 ) ;
END NETS
SPECIALNETS 1 ;
- VDD + USE POWER + ROUTED M1 100 + SHAPE STRIPE ( {6000 + pdn} 1000 ) ( {8000 + pdn} 1000 ) ;
END SPECIALNETS
END DESIGN
""")
        native.eccdb.Database.open_lef_def([lef], design).write_binary(path, codec="none")

    def prepare(step="routing", **kwargs):
        layout = next(edit_workspace.glob(f"*/output/gcd_{step}.def.gz"))
        source = layout.parent / "design.edb"
        staged = layout.parents[1] / ".chip-viewer/layout-edit/commands/bridge-1/routes-7.edb"
        staged.parent.mkdir(parents=True, exist_ok=True)
        write(source)
        write(staged, **kwargs)
        request = dict(
            bridge_id="bridge-1",
            command_id=7,
            source_sha256=digest(source),
            staged_sha256=digest(staged),
        )
        publish = partial(
            routes.publish_routes,
            edit_workspace,
            step,
            request,
            command_id="bridge-1:7",
            expected_revision=1,
        )
        return publish, source, staged, layout, request

    return prepare


@pytest.mark.parametrize(
    ("step", "move"),
    [("routing", dict(dx=300)), ("post_floorplan", dict(pdn=500)), ("filler", dict(dx=200))],
)
def test_publish_route_snapshot(route_case, edit_workspace, step, move):
    publish, source, staged, layout, request = route_case(step, **move)
    receipt = publish()
    assert receipt["workspace_revision"] == 2
    assert receipt["sha256"] == digest(source)
    assert receipt["applied_count"] == 1
    assert b"ROUTED" in gzip.decompress(layout.read_bytes())
    flow = json.loads((edit_workspace / "home/flow.json").read_bytes())
    states = {row["name"]: row["state"] for row in flow["steps"]}
    assert states[step] == "Success"
    if step == "routing":
        assert states["filler"] == "Unstart"
    assert not (edit_workspace / f"config/edit_{step}.json").exists()
    snapshot = read_engineering_snapshot(read_committed_workspace(edit_workspace))
    assert snapshot["stalePredecessor"]["invalidatedStepIds"] == receipt["invalidated_steps"]
    assert next(s["state"] for s in snapshot["flow"]["steps"] if s["name"] == step) == "Success"
    staged.unlink()
    assert publish() == receipt
    request["command_id"] = 8
    with pytest.raises(WorkspaceLifecycleError, match="Workspace changed"):
        publish(command_id="bridge-1:8")


@pytest.mark.parametrize(
    ("step", "changes"),
    [
        ("routing", dict(name="foreign", dx=100)),
        ("routing", dict(protected=10)),
        ("routing", dict(resize=20)),
        ("post_floorplan", dict(dx=30)),
        ("filler", {}),
    ],
)
def test_reject_non_route_edits(route_case, step, changes):
    publish, source, _, layout, request = route_case(step, **changes)
    with pytest.raises(RuntimeError):
        publish()
    assert digest(source) == request["source_sha256"]
    assert gzip.decompress(layout.read_bytes()) == b"original"


def test_reject_untrusted_route_input(route_case):
    publish, source, staged, _, request = route_case(dx=30)
    request["bridge_id"] = "../bridge-1"
    with pytest.raises(ValueError, match="identity"):
        publish()
    request["bridge_id"] = "bridge-1"
    staged.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        publish()
    staged.unlink()
    staged.symlink_to(source)
    with pytest.raises(ValueError, match="Unsafe"):
        publish()
    staged.unlink()
    staged.write_bytes(b"changed")
    source.write_bytes(b"new")
    with pytest.raises(WorkspaceLifecycleError, match="Source snapshot changed"):
        publish()


def test_route_rollback(route_case, edit_workspace, monkeypatch):
    publish, source, _, layout, request = route_case(dx=40)
    before = {path: path.read_bytes() for path in (edit_workspace / "home").glob("*.json")}

    def fail(*_args):
        raise OSError("injected receipt failure")

    monkeypatch.setattr(routes, "write_workspace_command", fail)
    with pytest.raises(OSError, match="injected"):
        publish()
    assert digest(source) == request["source_sha256"]
    assert gzip.decompress(layout.read_bytes()) == b"original"
    assert {path: path.read_bytes() for path in (edit_workspace / "home").glob("*.json")} == before


def test_derived_workspace_keeps_parent_and_recovers_scratch(route_case, tmp_path):
    publish, source, _, _, request = route_case(dx=40)
    shared = tmp_path / "parent.edb"
    shared.hardlink_to(source)
    abandoned = source.parent / ".route-publish-crashed"
    abandoned.mkdir()
    (abandoned / ".ecc-route-stage").touch()
    (abandoned / "candidate.edb").write_bytes(b"truncated")
    unrelated = source.parent / ".route-publish-other"
    unrelated.mkdir()
    receipt = publish()
    assert not abandoned.exists()
    assert unrelated.exists()
    assert digest(shared) == request["source_sha256"]
    assert not source.samefile(shared)
    assert receipt["sha256"] == digest(source)


def test_route_cli_rejects_bad_request_and_busy_workspace(edit_workspace, monkeypatch, capsys):
    import fcntl
    import io
    import sys

    from test.cli.test_cli_edit import invoke

    def run(request, step="routing"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        return invoke(
            edit_workspace,
            "publish-routes",
            "--command-id",
            "bridge:1",
            "--expected-revision",
            "1",
            "--no-wait",
            step=step,
        )

    assert run({"path": "/tmp/foreign"}) == 1
    assert json.loads(capsys.readouterr().out)[0]["error"] == "layout_edit_failed"
    request = dict(bridge_id="bridge", command_id=1, source_sha256="a" * 64, staged_sha256="b" * 64)
    assert run(request, step="placement") == 1
    assert json.loads(capsys.readouterr().out)[0]["error"] == "step_not_editable_with_edit"
    with edit_workspace.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert run(request) == 20
        assert json.loads(capsys.readouterr().out)[0]["error"] == "workspace_busy"
