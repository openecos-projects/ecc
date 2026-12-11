import json
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.project.consistency import ConsistencyFinding, repair_findings
from chipcompiler.project.manifest import load_manifest
from test.cli.project.test_project_reconcile import _project_and_spec


@pytest.fixture
def managed_project(tmp_path, minimal_ics55_pdk_factory):
    project, _, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    options = ["--project", str(project), "--plain"]
    rtl = Path(bindings["inputs"]["rtl-main"])
    (project / "gcd.v").write_bytes(rtl.read_bytes())
    assert cli_main.run(["project", "set", "design.rtl", "gcd.v", *options]) == 0
    assert cli_main.run(["project", "set", "flow.preset", "syn_sta", *options]) == 0
    assert cli_main.run(["workspace", "create", "trial", "--command-id", "create-1", *options]) == 0
    return project, options


@pytest.mark.parametrize("repair", [["doctor"], ["doctor", "--fix"], ["reconcile"]])
def test_repair_preserves_intentional_unregistration(managed_project, repair):
    project, options = managed_project
    workspace = project / "trial"
    flow = workspace / "home" / "flow.json"
    original_flow = flow.read_bytes()
    assert cli_main.run(["workspace", "delete", "trial", *options]) == 0

    assert cli_main.run(["project", *repair, *options]) == 0

    manifest = load_manifest(str(project))
    assert not manifest.workspaces
    assert flow.read_bytes() == original_flow
    assert cli_main.run(["workspace", "import", "trial", "--path", str(workspace), *options]) == 0
    imported = load_manifest(str(project))
    assert [entry.workspace_id for entry in imported.workspaces] == ["trial"]
    assert "unregistered_workspaces" not in imported.raw


def test_doctor_fix_rechecks_unregistration_when_applying_a_stale_finding(managed_project):
    project, options = managed_project
    workspace = project / "trial"
    manifest = load_manifest(str(project))
    assert cli_main.run(["workspace", "delete", "trial", *options]) == 0
    finding = ConsistencyFinding(
        "unregistered-directory",
        "trial",
        str(workspace),
        "workspace directory has no manifest entry",
    )

    (action,) = repair_findings(manifest, [finding])

    assert action.action == "unchanged"
    assert not load_manifest(str(project)).workspaces


def test_reconcile_can_register_a_new_generation_at_a_previous_path(managed_project):
    project, options = managed_project
    target = project / "trial"
    assert cli_main.run(["workspace", "delete", "trial", *options]) == 0
    manifest_path = project / "project.json"
    unregistered = manifest_path.read_bytes()
    target.rename(project / ".previous")
    assert cli_main.run(["workspace", "create", "trial", "--command-id", "create-2", *options]) == 0
    # Reconstruct a crash that published the new workspace before registration.
    manifest_path.write_bytes(unregistered)

    assert cli_main.run(["project", "reconcile", *options]) == 0

    assert [entry.workspace_id for entry in load_manifest(str(project)).workspaces] == ["trial"]
    ledger = json.loads((target / "home" / "workspace-commands.json").read_text())
    assert "create-2" in ledger["commands"]
