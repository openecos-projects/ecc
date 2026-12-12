import json

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.workspace_location import (
    WorkspacePathError,
    validate_new_workspace_location,
)
from chipcompiler.project import mutate_project_manifest
from chipcompiler.project.manifest import ManifestError
from chipcompiler.project.manifest_write import append_workspace_entry, manifest_workspace_entry
from test.cli.project import test_managed_workspace_fork_cli

completed_source = test_managed_workspace_fork_cli.completed_source


@pytest.fixture
def runnable_source(completed_source, tmp_path):
    project, source, steps = completed_source
    config = project / "ecc.toml"
    config.write_text(
        config.read_text()
        .replace('root = ""', f'root = "{tmp_path / "pdk"}"')
        .replace("rtl = []", 'rtl = ["source/origin/gcd.v"]')
    )
    return project, source, steps


@pytest.mark.parametrize("relative", ["rtl", "constraints", "experiments", "group/child"])
def test_project_local_workspace_requires_independent_directory(tmp_path, relative):
    project = tmp_path / "project"
    with pytest.raises(WorkspacePathError) as error:
        validate_new_workspace_location(str(project / relative), str(project))
    assert error.value.code == "workspace_path_unsafe"


def test_distinct_workspace_locations_are_accepted(tmp_path):
    project = tmp_path / "project"
    existing = tmp_path / "external" / "existing"
    for target in (project / "trial", existing.with_name("trial")):
        validate_new_workspace_location(str(target), str(project), [str(existing)])


@pytest.mark.parametrize("relative", ["existing/child", "."])
def test_external_workspace_locations_cannot_overlap(tmp_path, relative):
    project = tmp_path / "project"
    parent = tmp_path / "external"
    with pytest.raises(WorkspacePathError) as error:
        validate_new_workspace_location(
            str(parent / relative), str(project), [str(parent / "existing")]
        )
    assert error.value.code == "workspace_path_unsafe"


def test_run_rejects_nested_and_unresolvable_workspace_paths(runnable_source, capsys):
    project, source, _ = runnable_source
    manifest = (project / "project.json").read_bytes()
    loop = project / "loop"
    loop.symlink_to(loop.name)
    capsys.readouterr()

    nested = source / "nested"
    for target in (nested, loop):
        assert (
            cli_main.run(
                [
                    "run",
                    "--from",
                    "synthesis",
                    "--to",
                    "synthesis",
                    "--project",
                    str(project),
                    "--workspace",
                    str(target),
                    "--plain",
                ]
            )
            == 1
        )

        assert not target.exists()
        assert (project / "project.json").read_bytes() == manifest
        assert "error=workspace_path_unsafe" in capsys.readouterr().out


def test_manifest_append_rechecks_path_overlap(completed_source):
    project, source, _ = completed_source
    manifest = (project / "project.json").read_bytes()
    outcome = append_workspace_entry(
        str(project),
        workspace_id="nested",
        name="nested",
        workspace_path=str(source / "nested"),
        start_step="synthesis",
        end_step="harden",
        status="not_started",
    )
    assert outcome == "conflict_path"
    assert (project / "project.json").read_bytes() == manifest


def test_manifest_mutation_rechecks_path_overlap(completed_source):
    project, source, _ = completed_source
    manifest = (project / "project.json").read_bytes()

    with pytest.raises(ManifestError, match="Workspace registration conflicts"):
        mutate_project_manifest(
            project,
            {
                "type": "register_workspace",
                "workspace_id": "nested",
                "workspace_path": str(source / "nested"),
            },
        )

    assert (project / "project.json").read_bytes() == manifest


def _write_legacy_registration(project, target):
    path = project / "project.json"
    manifest = json.loads(path.read_text())
    manifest["workspaces"].append(
        manifest_workspace_entry(
            target.name,
            name=target.name,
            workspace_path=str(target.relative_to(project)),
            start_step="synthesis",
            end_step="harden",
            status="not_started",
            now="2026-01-01T00:00:00Z",
        )
    )
    path.write_text(json.dumps(manifest))
    return path.read_bytes()


def test_fork_does_not_publish_over_a_registered_child_path(completed_source, capsys):
    project, _source, _ = completed_source
    target = project / "branch"
    manifest = _write_legacy_registration(project, target / "nested")
    capsys.readouterr()

    result = cli_main.run(
        [
            "workspace",
            "fork",
            "source",
            "branch",
            "--from",
            "pre_floorplan",
            "--project",
            str(project),
            "--plain",
        ]
    )

    assert result == 1
    assert "Workspace registration conflicts with: branch" in capsys.readouterr().out
    assert not target.exists()
    assert (project / "project.json").read_bytes() == manifest


@pytest.mark.parametrize(
    "command",
    [
        ["run", "--workspace", "source", "--overwrite"],
        ["workspace", "refresh", "source", "--force"],
        ["workspace", "delete", "source", "--delete-directory"],
    ],
)
def test_operations_keep_an_existing_nested_registration(runnable_source, capsys, command):
    project, source, _ = runnable_source
    child = source / "nested"
    child.mkdir()
    artifact = child / "artifact"
    artifact.write_bytes(b"protected")
    manifest = _write_legacy_registration(project, child)
    capsys.readouterr()

    assert cli_main.run([*command, "--project", str(project), "--plain"]) == 1

    assert "error=workspace_path_unsafe" in capsys.readouterr().out
    assert artifact.read_bytes() == b"protected"
    assert (project / "project.json").read_bytes() == manifest
