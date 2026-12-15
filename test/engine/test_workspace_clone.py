"""Tests for safe hardlink workspace cloning and continuation/bounded provenance."""

import gzip
import json
import os
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import load_workspace
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.engine import create_workspace_from_spec
from chipcompiler.engine.snapshot.store import (
    create_engineering_snapshot,
    read_engineering_snapshot_from_directory,
)
from chipcompiler.engine.workspace.provenance import (
    read_upstream_provenance,
    verify_inherited_layout_integrity,
)
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.project import mutate_project_manifest
from test.flow_fixture import publish_response


@pytest.fixture
def completed_project(tmp_path, minimal_ics55_pdk_factory):
    project = tmp_path / "project"
    assert cli_main.run(["init", str(project), "--design-name", "gcd"]) == 0
    fixture = Path(__file__).parents[1] / "fixtures" / "workspace_spec" / "valid.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    bindings = payload["workspaceBindings"]
    bindings["inputs"] = {
        key: str(fixture.parent / value) for key, value in bindings["inputs"].items()
    }
    bindings["pdk"]["root"] = str(minimal_ics55_pdk_factory(tmp_path / "pdk"))
    source = project / "ws_base"
    workspace = create_workspace_from_spec(source, payload["workspaceSpec"], bindings)
    flow = build_flow_for_workspace(workspace)
    for record in workspace.flow.steps():
        record["state"] = "Success"
        publish_response(Path(workspace.directory), recorded_step_directory(record))
    assert flow.save()
    for step in flow.workspace_steps:
        if step.output.verilog is not None:
            step.output.verilog.write_bytes(
                gzip.compress(f"// {step.name}\nmodule gcd(); endmodule\n".encode())
            )
        if step.output.def_ is not None:
            step.output.def_.write_bytes(gzip.compress(f"# {step.name}\nVERSION 5.8 ;\n".encode()))
        if getattr(step.output, "gds", None) is not None:
            step.output.gds.write_bytes(b"GDS-BINARY-" + step.name.encode())
    create_engineering_snapshot(workspace, workspace_id="ws_base")
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": "ws_base",
            "workspace_path": str(source),
        },
    )
    return project, source, flow.workspace_steps


def test_continuation_fork_to_harden_hardlinks_upstream_and_preserves_rtl(completed_project):
    project, source, steps = completed_project
    source_before = {
        path.relative_to(source): path.read_bytes()
        for directory in ("home", "config", "origin")
        for path in (source / directory).rglob("*")
        if path.is_file()
    }

    rc = cli_main.run(
        [
            "workspace",
            "fork",
            "ws_base",
            "ws_cont",
            "--project",
            str(project),
            "--from",
            "placement",
            "--to",
            "harden",
            "--plain",
        ]
    )
    assert rc == 0
    target = project / "ws_cont"
    ws = load_workspace(target)
    step_names = [record["name"] for record in ws.flow.steps()]
    assert step_names[0] == "synthesis"
    assert step_names[-1] == "harden"
    placement_idx = step_names.index("placement")
    assert all(record["state"] == "Success" for record in ws.flow.steps()[:placement_idx])
    assert all(record["state"] == "Unstart" for record in ws.flow.steps()[placement_idx:])

    # Heavy upstream artifact is hardlinked (same inode); metadata JSON is always a fresh copy.
    syn_rel = steps[0].output.verilog.relative_to(source)
    assert os.stat(source / syn_rel).st_ino == os.stat(target / syn_rel).st_ino
    assert (
        os.stat(source / "home" / "flow.json").st_ino
        != os.stat(target / "home" / "flow.json").st_ino
    )
    assert (
        os.stat(source / "config" / "db_ecc.json").st_ino
        != os.stat(target / "config" / "db_ecc.json").st_ino
    )

    # Provenance records continuation mode without leaking source path into snapshot.
    prov = read_upstream_provenance(target)
    assert prov is not None
    assert prov["mode"] == "continuation"
    assert prov["source_workspace_id"] == "ws_base"
    assert prov["branch_step"] == "placement"
    assert "synthesis" in prov["inherited_steps"]
    assert prov["lineage_chain"][-1]["workspace_id"] == "ws_base"
    snapshot = read_engineering_snapshot_from_directory(target)
    assert str(source) not in json.dumps(snapshot)

    # Source workspace remains byte-identical.
    assert all((source / rel).read_bytes() == data for rel, data in source_before.items())


def test_explicit_bounded_flag_forces_bounded_mode_and_keeps_synthesis_golden(completed_project):
    project, source, steps = completed_project
    syn_bytes = steps[0].output.verilog.read_bytes()

    rc = cli_main.run(
        [
            "workspace",
            "fork",
            "ws_base",
            "ws_bounded",
            "--project",
            str(project),
            "--from",
            "placement",
            "--to",
            "harden",
            "--bounded",
            "--plain",
        ]
    )
    assert rc == 0
    target = project / "ws_bounded"
    ws = load_workspace(target)
    step_names = [record["name"] for record in ws.flow.steps()]
    assert step_names[0] == "placement"
    assert step_names[-1] == "harden"
    assert ws.design.golden_verilog is not None
    assert ws.design.golden_verilog.read_bytes() == syn_bytes

    prov = read_upstream_provenance(target)
    assert prov is not None
    assert prov["mode"] == "bounded"
    assert prov["source_workspace_id"] == "ws_base"
    assert prov["entry_step"] == "placement"
    assert prov["entry_inputs"]["verilog"]["sha256"]
    assert prov["entry_inputs"]["def"]["sha256"]
    assert prov["entry_inputs"]["golden_verilog"]["sha256"]


def test_late_stage_continuation_tracks_and_verifies_filler_digests(completed_project):
    project, _source, _steps = completed_project
    rc = cli_main.run(
        [
            "workspace",
            "fork",
            "ws_base",
            "ws_sta",
            "--project",
            str(project),
            "--from",
            "sta",
            "--to",
            "harden",
            "--plain",
        ]
    )
    assert rc == 0
    target = project / "ws_sta"
    ws = load_workspace(target)
    prov = read_upstream_provenance(target)
    assert prov is not None
    assert "filler" in prov["inherited_steps"]
    assert prov["inherited_steps"]["filler"]["outputs"]["def"]["sha256"]
    assert verify_inherited_layout_integrity(ws, prov) == []

    # Mutate filler DEF (unlink hardlink first) and verify mismatch detection.
    filler_def_rel = prov["inherited_steps"]["filler"]["outputs"]["def"]["path"]
    filler_def = target / filler_def_rel
    filler_def.unlink()
    filler_def.write_bytes(b"TAMPERED-DEF")
    mismatches = verify_inherited_layout_integrity(ws, prov)
    assert len(mismatches) == 1
    assert mismatches[0]["role"] == "def"
