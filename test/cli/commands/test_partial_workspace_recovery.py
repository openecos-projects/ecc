import json
import os

from chipcompiler.cli import main as cli_main


def _failing_create_workspace(**kwargs):
    os.makedirs(os.path.join(kwargs["directory"], "home"))
    raise RuntimeError("rtl copy failed")


class TestPartialWorkspaceRecovery:
    def test_failed_creation_removes_fresh_target(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        mock_pdk_validation,
        monkeypatch,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "exp1")
        monkeypatch.setattr(
            "chipcompiler.storage.workspace.create_workspace", _failing_create_workspace
        )

        rc = cli_main.run(["run", "--project", project_dir, "--workspace", "exp1", "--plain"])

        assert rc == 1
        assert plain_records(capsys.readouterr().out) == [
            {
                "kind": "error",
                "error": "workspace_failed",
                "workspace_id": "exp1",
                "workspace": run_dir,
                "reason": "rtl copy failed",
            },
        ]
        assert not os.path.lexists(run_dir)
        # Fresh creation publishes the Workspace before registering it.  A
        # failed create therefore leaves no stale Project registration; the
        # reconciliation command can still inspect the orphan evidence.
        with open(os.path.join(project_dir, "project.json")) as f:
            manifest = json.load(f)
        assert manifest["workspaces"] == []

    def test_existing_dir_without_overwrite_preserves_content(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        mock_pdk_validation,
        spy_mutations,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "exp1")
        os.makedirs(run_dir)
        keep = os.path.join(run_dir, "keep.txt")
        with open(keep, "w") as f:
            f.write("precious\n")
        mutations = spy_mutations()

        rc = cli_main.run(["run", "--project", project_dir, "--workspace", "exp1", "--plain"])

        assert rc == 1
        assert plain_records(capsys.readouterr().out) == [
            {
                "kind": "error",
                "error": "run_exists",
                "workspace_id": "exp1",
                "workspace": run_dir,
                "overwrite": f"ecc run --overwrite --project {project_dir} --workspace exp1",
            },
        ]
        assert mutations == {"chmod": [], "rmtree": []}
        with open(keep) as f:
            assert f.read() == "precious\n"

    def test_failed_creation_after_overwrite_restores_previous(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        create_flow_json,
        mock_pdk_validation,
        monkeypatch,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "exp1")
        create_flow_json(run_dir)
        with open(os.path.join(run_dir, "home", "flow.json")) as f:
            previous_ledger = f.read()
        monkeypatch.setattr(
            "chipcompiler.storage.workspace.create_workspace", _failing_create_workspace
        )

        rc = cli_main.run(
            ["run", "--project", project_dir, "--workspace", "exp1", "--overwrite", "--plain"]
        )

        assert rc == 1
        assert plain_records(capsys.readouterr().out) == [
            {
                "kind": "error",
                "error": "workspace_failed",
                "workspace_id": "exp1",
                "workspace": run_dir,
                "reason": "rtl copy failed",
            },
        ]
        # The partial replacement is gone, but the previous workspace was
        # only renamed aside, not deleted: a failed creation puts it back.
        assert not any("overwritten" in name for name in os.listdir(project_dir))
        assert not os.path.lexists(os.path.join(run_dir, "home", "params.toml"))
        with open(os.path.join(run_dir, "home", "flow.json")) as f:
            assert f.read() == previous_ledger

    def test_lost_ownership_race_preserves_active_workspace(
        self,
        tmp_path,
        capsys,
        create_cli_project,
        mock_pdk_validation,
        spy_mutations,
        plain_records,
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "exp1")
        # A concurrent run won the target and is mid-population: this
        # process loses the atomic create and must stop before writing.
        os.makedirs(os.path.join(run_dir, "home"))
        mutations = spy_mutations()

        rc = cli_main.run(["run", "--project", project_dir, "--workspace", "exp1", "--plain"])

        assert rc == 1
        assert plain_records(capsys.readouterr().out) == [
            {
                "kind": "error",
                "error": "run_exists",
                "workspace_id": "exp1",
                "workspace": run_dir,
                "overwrite": f"ecc run --overwrite --project {project_dir} --workspace exp1",
            },
        ]
        assert mutations["rmtree"] == []
        assert os.path.isdir(os.path.join(run_dir, "home"))

    def test_empty_dir_without_overwrite_reports_run_exists(
        self, tmp_path, capsys, create_cli_project, mock_pdk_validation, plain_records
    ):
        mock_pdk_validation()
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "exp1")
        os.makedirs(run_dir)

        rc = cli_main.run(["run", "--project", project_dir, "--workspace", "exp1", "--plain"])

        assert rc == 1
        assert plain_records(capsys.readouterr().out) == [
            {
                "kind": "error",
                "error": "run_exists",
                "workspace_id": "exp1",
                "workspace": run_dir,
                "overwrite": f"ecc run --overwrite --project {project_dir} --workspace exp1",
            },
        ]
        assert os.listdir(run_dir) == []

    def test_nonexistent_workspace_run_leaves_no_artifacts(self, tmp_path, capsys, plain_records):
        """A failed --workspace run must not mutate the tree: no parent
        directories, no sibling lock file."""
        workspace_path = os.path.join(str(tmp_path), "new", "sub", "ws")

        rc = cli_main.run(["run", "--workspace", workspace_path, "--plain"])

        assert rc == 1
        records = plain_records(capsys.readouterr().out)
        assert any(r.get("error") == "workspace_path_unsafe" for r in records)
        assert not os.path.exists(os.path.join(str(tmp_path), "new"))


def test_overwrite_snapshot_failure_restores_registered_workspace(
    fresh_project, monkeypatch, capsys
):
    args = ["--project", str(fresh_project), "--plain"]
    assert cli_main.run(["workspace", "create", "old", *args]) == 0
    target = fresh_project / "old"
    original_inode = target.stat().st_ino
    original_manifest = (fresh_project / "project.json").read_bytes()
    capsys.readouterr()

    def fail_snapshot(*args, **kwargs):
        raise OSError("snapshot write failed")

    monkeypatch.setattr(
        "chipcompiler.engine.snapshot.store.create_engineering_snapshot", fail_snapshot
    )
    assert cli_main.run(["run", "--workspace", "old", "--overwrite", *args]) == 1
    assert "error=flow_failed" in capsys.readouterr().out
    assert target.stat().st_ino == original_inode
    assert (fresh_project / "project.json").read_bytes() == original_manifest
    assert not list(fresh_project.glob("old.overwritten-*"))
