import shutil

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.project_application import reconcile_project_state
from chipcompiler.engine import create_workspace_from_spec, update_workspace_from_spec
from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
from chipcompiler.engine.workspace.lifecycle import PENDING_REFRESH_SNAPSHOT
from chipcompiler.project import load_project_manifest, mutate_project_manifest
from chipcompiler.project.consistency import find_inconsistencies, repair_findings
from chipcompiler.project.manifest import load_manifest
from chipcompiler.project.manifest_write import append_workspace_entry
from test.cli.project.test_project_reconcile import _project_and_spec, _register


def test_unresolved_refresh_is_preserved_until_reconciled(tmp_path, minimal_ics55_pdk_factory):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = project / "baseline"
    create_workspace_from_spec(workspace, spec, bindings, "create-1")
    _register(project, "baseline")
    staging = project / ".baseline.staging-pending"
    shutil.copytree(workspace, staging)
    update = ["workspace", "refresh", "baseline", "--force", "--project", str(project), "--plain"]
    manifest = (project / "project.json").read_bytes()
    assert cli_main.run(update) == 1
    assert cli_main.run(["project", "doctor", "--fix", "--project", str(project), "--plain"]) == 1
    assert staging.is_dir()
    assert (project / "project.json").read_bytes() == manifest
    assert reconcile_project_state(project, blocking=True).errors
    assert [entry["workspace_id"] for entry in load_project_manifest(project)["workspaces"]] == [
        "baseline"
    ]


def test_reconcile_summary_discloses_recovery_failure(tmp_path, minimal_ics55_pdk_factory, capsys):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = project / "baseline"
    create_workspace_from_spec(workspace, spec, bindings, "create-1")
    _register(project, "baseline")
    shutil.copytree(workspace, project / ".baseline.staging-pending")
    capsys.readouterr()
    result = cli_main.run(["project", "reconcile", "--project", str(project), "--plain"])
    assert result == 1
    assert "status=failed" in capsys.readouterr().out


def test_doctor_preserves_registration_during_an_incomplete_exchange(
    tmp_path, minimal_ics55_pdk_factory
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = project / "baseline"
    create_workspace_from_spec(workspace, spec, bindings, "create-1")
    _register(project, "baseline")
    workspace.rename(project / ".baseline.staging-pending.exchange-old")
    manifest = (project / "project.json").read_bytes()

    assert cli_main.run(["project", "doctor", "--fix", "--project", str(project), "--plain"]) == 1

    assert (project / "project.json").read_bytes() == manifest


def test_reconcile_discards_a_provably_unpublished_refresh(tmp_path, minimal_ics55_pdk_factory):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = project / "baseline"
    create_workspace_from_spec(workspace, spec, bindings)
    _register(project, "baseline")
    previous = project / "previous"
    shutil.copytree(workspace, previous)
    update_workspace_from_spec(workspace, 1, spec, bindings)
    staging = project / ".baseline.staging-crash"
    workspace.rename(staging)
    previous.rename(workspace)
    home = staging / "home"
    (home / "engineering-snapshot.json").rename(home / PENDING_REFRESH_SNAPSHOT)

    report = reconcile_project_state(project, blocking=True)

    assert report.errors == ()
    assert "refresh_exchange:baseline" in report.repairs
    assert not staging.exists()
    assert read_engineering_snapshot_from_directory(workspace)["workspaceRevision"] == 1


def test_reconcile_recovers_refresh_without_explicit_command_id(
    tmp_path, minimal_ics55_pdk_factory
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = project / "baseline"
    create_workspace_from_spec(workspace, spec, bindings)
    _register(project, "baseline")
    previous = project / "previous"
    shutil.copytree(workspace, previous)
    update_workspace_from_spec(workspace, 1, spec, bindings)
    staging = project / ".baseline.staging-crash"
    previous.rename(staging)

    report = reconcile_project_state(project, blocking=True)

    assert report.errors == ()
    assert "refresh_exchange:baseline" in report.repairs
    assert not staging.exists()
    assert read_engineering_snapshot_from_directory(workspace)["workspaceRevision"] == 2


@pytest.mark.parametrize(
    ("phase", "relative_workspace"),
    [
        ("before_exchange", "baseline"),
        ("after_exchange", "legacy/baseline"),
        ("between_renames", "baseline"),
    ],
)
def test_reconcile_retains_backup_across_refresh_exchange(
    tmp_path, minimal_ics55_pdk_factory, phase, relative_workspace
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = project / relative_workspace
    mutate_project_manifest(
        project,
        {
            "type": "register_workspace",
            "workspace_id": "baseline",
            "workspace_path": str(workspace),
        },
    )
    create_workspace_from_spec(workspace, spec, bindings)
    (workspace / "old-output").write_text("previous generation")
    updated = update_workspace_from_spec(workspace, 1, spec, bindings, retain_backup=True)
    backup = updated.backup_directory
    assert backup is not None
    staging = workspace.with_name(".baseline.staging-crash")
    if phase == "after_exchange":
        backup.rename(staging)
    else:
        workspace.rename(staging)
        backup.rename(
            workspace
            if phase == "before_exchange"
            else staging.with_name(f"{staging.name}.exchange-old")
        )

    report = reconcile_project_state(project, blocking=True)

    assert report.errors == ()
    assert "refresh_exchange:baseline" in report.repairs
    assert not staging.exists()
    assert (backup / "old-output").read_text() == "previous generation"
    assert read_engineering_snapshot_from_directory(workspace)["workspaceRevision"] == 2
    entries = load_project_manifest(project)["workspaces"]
    assert entries[1]["status"] == "archived"
    assert entries[1]["source_workspace_id"] == "baseline"


def test_failed_refresh_backup_rename_leaves_old_generation_for_reconcile(
    tmp_path, minimal_ics55_pdk_factory, monkeypatch
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = _register(project, "baseline")
    create_workspace_from_spec(workspace, spec, bindings)
    (workspace / "old-output").write_text("previous generation")
    occupied = project / ".baseline.replace-backup-1"
    occupied.mkdir()
    (occupied / "previous-backup").touch()

    with monkeypatch.context() as mocked:
        mocked.setattr("chipcompiler.engine.workspace.backup._free_backup_path", lambda _: occupied)
        with pytest.raises(OSError, match="Could not archive"):
            update_workspace_from_spec(workspace, 1, spec, bindings, retain_backup=True)
    (staging,) = project.glob(".baseline.staging-*")
    assert (staging / "old-output").is_file()

    report = reconcile_project_state(project, blocking=True)

    assert report.errors == ()
    assert (project / ".baseline.replace-backup-2" / "old-output").is_file()
    assert (occupied / "previous-backup").is_file()


def test_doctor_keeps_external_workspace_registration_for_portable_recovery(
    tmp_path, minimal_ics55_pdk_factory, capsys
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    workspace = tmp_path / "external" / "baseline"
    create_workspace_from_spec(workspace, spec, bindings)
    assert (
        append_workspace_entry(
            str(project),
            workspace_id="baseline",
            name="baseline",
            workspace_path=str(workspace),
            start_step="synthesis",
            end_step="harden",
            status="not_started",
        )
        == "registered"
    )
    result = update_workspace_from_spec(workspace, 1, spec, bindings, retain_backup=True)
    backup = result.backup_directory
    assert backup is not None
    staging = workspace.with_name(".baseline.staging-crash")
    workspace.rename(staging)
    backup.rename(staging.with_name(f"{staging.name}.exchange-old"))
    manifest = (project / "project.json").read_bytes()
    capsys.readouterr()

    assert cli_main.run(["project", "doctor", "--fix", "--project", str(project), "--plain"]) == 1
    assert "check=refresh-staging" in capsys.readouterr().out
    assert (project / "project.json").read_bytes() == manifest

    report = reconcile_project_state(project, blocking=True)

    assert report.errors == ()
    assert read_engineering_snapshot_from_directory(workspace)["workspaceRevision"] == 2
    assert read_engineering_snapshot_from_directory(backup)["workspaceRevision"] == 1


def test_doctor_rechecks_refresh_evidence_before_unregistering_missing_workspace(
    tmp_path, minimal_ics55_pdk_factory
):
    project, spec, bindings = _project_and_spec(tmp_path, minimal_ics55_pdk_factory)
    _register(project, "baseline")
    manifest = load_manifest(str(project))
    findings = find_inconsistencies(manifest)
    assert [finding.check for finding in findings] == ["missing-directory"]
    create_workspace_from_spec(project / ".baseline.staging-crash.exchange-old", spec, bindings)
    before = (project / "project.json").read_bytes()

    (action,) = repair_findings(manifest, findings)

    assert action.action == "failed"
    assert "ecc project reconcile" in action.detail
    assert (project / "project.json").read_bytes() == before
