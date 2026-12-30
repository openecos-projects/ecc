import fcntl
import hashlib
import io
import json
import sys

import pytest

from chipcompiler.cli.main import run


def invoke(root, *args, step="routing", mode="--json"):
    return run(
        [
            "edit",
            *args,
            "--project",
            str(root.parent),
            "--workspace",
            root.name,
            "--step",
            step,
            *([mode] if mode else []),
        ]
    )


@pytest.mark.parametrize("mode", ["", "--plain", "--json"])
@pytest.mark.parametrize("domain", ["pdn", "net"])
@pytest.mark.parametrize(
    ("command", "flags"),
    [
        ("add-wire", ["--net", "v", "--layer", "M1", "--points", "0,0 0,1"]),
        ("move-wire", ["--net", "v", "--bbox", "0,0,2,4", "--dx", "1", "--dy", "2"]),
        ("resize-wire", ["--shape-id", "1", "--new-points", "0,1 0,2"]),
        ("remove-wire", ["--shape-id", "1"]),
        ("add-via", ["--net", "v", "--at", "2,4", "--from-layer", "M1", "--to-layer", "M5"]),
        ("move-via", ["--shape-id", "1", "--at", "1,2"]),
        ("remove-via", ["--shape-id", "1"]),
        ("set-status", ["--shape-id", "1", "--status", "cover"]),
    ],
)
def test_single_op(edit_workspace, capsys, domain, command, flags, mode):
    assert invoke(edit_workspace, domain, command, *flags, "--commit-step-output", mode=mode) == 0
    output = capsys.readouterr().out
    if mode == "--json":
        assert json.loads(output)[0]["applied_count"] == 1
    elif mode == "--plain":
        assert "applied_count=1" in output
    else:
        assert "applied count: 1" in output
    (op,) = json.loads((edit_workspace / "config/edit_routing.json").read_text())["ops"]
    assert (op["op"], op["domain"]) == (command.replace("-", "_"), domain)
    if command == "add-wire":
        assert op["points"] == [[0, 0], [0, 2000]]


@pytest.mark.parametrize("option", ["--use", "--net-use"])
@pytest.mark.parametrize(
    ("command", "geometry"),
    [
        ("add-wire", ["--layer", "M1", "--points", "0,0 0,1"]),
        ("add-via", ["--at", "2,4", "--via-master", "VIA1"]),
    ],
)
def test_pdn_net_use(edit_workspace, command, geometry, option):
    assert invoke(edit_workspace, "pdn", command, "--net", "VDD", *geometry, option, "power") == 0
    (op,) = json.loads((edit_workspace / "config/edit_routing.json").read_text())["ops"]
    assert op["net_use"] == "power"


def test_commands_and_exit_codes(edit_workspace, capsys, monkeypatch):
    root = edit_workspace
    assert invoke(root, "inspect", mode="--plain") == 0
    assert "dbu_per_micron=2000" in capsys.readouterr().out
    patch = json.dumps(
        {
            "schema_version": 1,
            "units": "dbu",
            "ops": [{"op": "remove_wire", "domain": "net", "target": {"shape_id": 10}}],
        }
    )
    for action in ["verify", "apply", "apply"]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(patch))
        flags = (
            []
            if action == "verify"
            else ["--command-id", "retry", "--expected-revision", "1", "--no-commit-step-output"]
        )
        assert invoke(root, action, "-", *flags) == 0
        (result,) = json.loads(capsys.readouterr().out)
        assert result["applied_count"] == 1
    states = {
        row["name"]: row["state"]
        for row in json.loads((root / "home/flow.json").read_text())["steps"]
    }
    assert states["routing"] == "Unstart"
    assert invoke(root, "show", "--format", "tcl", mode="") == 0
    tcl = capsys.readouterr().out
    target = root.parent / "edits.tcl"
    assert invoke(root, "export", "--output", str(target), "--format", "tcl", mode="--plain") == 0
    capsys.readouterr()
    assert target.read_text() == tcl
    assert invoke(root, "reset", "--expected-revision", "1") == 21
    assert json.loads(capsys.readouterr().out)[0]["error"] == "revision_conflict"
    with (root.parent / (root.name + ".lock")).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert invoke(root, "reset", "--no-wait") == 20
        assert json.loads(capsys.readouterr().out)[0]["error"] == "workspace_busy"
    assert invoke(root, "reset") == 0
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", io.StringIO(patch))
    assert invoke(root, "verify", "-", step="post_floorplan") == 1
    assert json.loads(capsys.readouterr().out)[0]["error"] == "domain_not_allowed_for_step"


def test_file_patch_export_and_replay(edit_workspace, capsys, tmp_path):
    root = edit_workspace
    patch = {
        "schema_version": 1,
        "units": "dbu",
        "ops": [
            {
                "domain": "pdn",
                "op": "move_via",
                "target": {"net": "VSS", "layer": "M1", "bbox": [1, 2, 3, 4]},
                "dx": 9,
                "dy": -7,
            }
        ],
    }
    source = tmp_path / "move.json"
    source.write_text(json.dumps(patch))
    for action in ["verify", "apply"]:
        assert invoke(root, action, str(source), step="post_floorplan") == 0
    capsys.readouterr()
    assert invoke(root, "show", step="post_floorplan") == 0
    (history,) = json.loads(capsys.readouterr().out)
    expected = {**patch, "step": "post_floorplan", "dbu_per_micron": 2000}
    assert history == expected
    target = tmp_path / "history.json"
    assert (
        invoke(root, "export", "--output", str(target), "--format", "json", step="post_floorplan")
        == 0
    )
    assert json.loads(target.read_text()) == expected
    assert invoke(root, "verify", str(target), step="post_floorplan") == 0


def test_export_defaults_to_json_for_eccdb_and_rejects_tcl(edit_workspace, capsys, tmp_path):
    source = next(edit_workspace.glob("*/output/gcd_routing.def.gz")).with_name("design.edb")
    source.write_bytes(b"route snapshot")
    target = tmp_path / "history.json"
    assert invoke(edit_workspace, "export", "--output", str(target)) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"step": "routing", "output": str(target), "format": "json"}
    ]
    history = target.read_bytes()
    assert json.loads(history) == {
        "schema_version": 2,
        "backend": "eccdb",
        "step": "routing",
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "ops": [],
    }
    assert invoke(edit_workspace, "export", "--output", str(target), "--format", "tcl") == 1
    (error,) = json.loads(capsys.readouterr().out)
    assert error["error"] == "layout_edit_failed"
    assert error["reason"] == "ECCDB route history is available as JSON only"
    assert target.read_bytes() == history


def test_export_defaults_to_tcl_for_legacy_edits(edit_workspace, capsys, tmp_path):
    target = tmp_path / "history.tcl"
    assert invoke(edit_workspace, "show", "--format", "tcl") == 0
    (expected,) = json.loads(capsys.readouterr().out)
    assert invoke(edit_workspace, "export", "--output", str(target)) == 0
    (result,) = json.loads(capsys.readouterr().out)
    assert result["format"] == "tcl"
    assert target.read_text() == expected["tcl"]
