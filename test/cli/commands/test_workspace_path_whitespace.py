"""A workspace path with whitespace and a flow that has Sizer steps (#594)."""

import json

import pytest

from chipcompiler.cli import main as cli_main

REASON = "the path contains whitespace, which Sizer (preplace, timing_optimization) cannot read: "


def _new_project(tmp_path, monkeypatch, directory="project", *, preset=None):
    from chipcompiler.data import SkippableStepEnum, StepEnum, ToolName
    from chipcompiler.rtl2gds import builder as rtl2gds_builder

    # Exercise the legacy Sizer whitespace guard even though default rtl2gds uses ecc-placeopt.
    sizer_chain = tuple(
        (step, ToolName.SIZER.value)
        if step in {StepEnum.PREPLACE, SkippableStepEnum.TIMING_OPT}
        else (step, tool)
        for step, tool in rtl2gds_builder._RTL2GDS_CHAIN
    )
    monkeypatch.setattr(rtl2gds_builder, "_RTL2GDS_CHAIN", sizer_chain)
    monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
    project_dir = tmp_path / directory
    project_dir.parent.mkdir(parents=True, exist_ok=True)
    assert cli_main.run(["init", str(project_dir)]) == 0
    assert (
        cli_main.run(["project", "set", "design.rtl", "project.v", "--project", str(project_dir)])
        == 0
    )
    (project_dir / "project.v").write_text("module project(input clk); endmodule\n")
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (pdk / "VERSION").write_text("ics55-v2\n")
    monkeypatch.setenv("ECC_PDK_ROOT", str(pdk))
    monkeypatch.setattr(
        "chipcompiler.cli.project.config._validate_pdk_contents",
        lambda name, root, overrides=None: None,
    )
    if preset is not None:
        assert (
            cli_main.run(["project", "set", "flow.preset", preset, "--project", str(project_dir)])
            == 0
        )
    return project_dir


def _records(args, capsys, plain_records):
    capsys.readouterr()
    rc = cli_main.run([*args, "--plain"])
    return rc, plain_records(capsys.readouterr().out)


def _path_warnings(records):
    return [r for r in records if r.get("warning") == "workspace_path_whitespace"]


def _left_behind(project_dir):
    return sorted(
        path.name
        for path in project_dir.iterdir()
        if path.is_dir() and path.name != "rtl" or path.name.endswith(".lock")
    )


class TestCheckWarnsAboutWhitespace:
    def test_a_project_directory_with_a_space_is_checked_with_a_warning(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = _new_project(tmp_path, monkeypatch, "my designs/project")

        rc, records = _records(["check", "--project", str(project_dir)], capsys, plain_records)

        assert rc == 0
        assert records[0]["status"] == "checked"
        (warning,) = _path_warnings(records)
        assert warning["path"] == str(project_dir)
        assert warning["reason"].startswith(REASON + str(project_dir))

    def test_a_directory_without_whitespace_gets_no_warning(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = _new_project(tmp_path, monkeypatch)

        rc, records = _records(["check", "--project", str(project_dir)], capsys, plain_records)

        assert rc == 0
        assert _path_warnings(records) == []

    def test_a_flow_without_a_sizer_step_gets_no_warning(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = _new_project(tmp_path, monkeypatch, "my designs/project", preset="syn_sta")

        rc, records = _records(["check", "--project", str(project_dir)], capsys, plain_records)

        assert rc == 0
        assert _path_warnings(records) == []


class TestFreshWorkspaceIsRefused:
    @pytest.mark.parametrize(
        ("directory", "workspace"),
        [("my designs/project", "w"), ("project", "my ws")],
        ids=["space in the project path", "space in the name"],
    )
    @pytest.mark.parametrize("command", ["workspace create", "run"])
    def test_nothing_is_created(
        self, tmp_path, monkeypatch, capsys, plain_records, directory, workspace, command
    ):
        project_dir = _new_project(tmp_path, monkeypatch, directory)
        before = _left_behind(project_dir)
        args = (
            ["workspace", "create", workspace]
            if command == "workspace create"
            else ["run", "--workspace", workspace]
        )

        rc, records = _records([*args, "--project", str(project_dir)], capsys, plain_records)

        assert rc == 1
        (record,) = records
        assert record["error"] == "workspace_path_whitespace"
        assert record["workspace_id"] == workspace
        assert record["reason"].startswith(REASON + str(project_dir / workspace))
        assert _left_behind(project_dir) == before
        assert json.loads((project_dir / "project.json").read_text())["workspaces"] == []

    def test_a_bare_run_names_the_default_workspace(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = _new_project(tmp_path, monkeypatch, "my designs/project")

        rc, records = _records(["run", "--project", str(project_dir)], capsys, plain_records)

        assert rc == 1
        assert records[0]["error"] == "workspace_path_whitespace"
        assert records[0]["workspace"] == str(project_dir / "default")

    def test_a_flow_without_a_sizer_step_is_not_refused_for_its_path(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = _new_project(tmp_path, monkeypatch, "my designs/project", preset="syn_sta")

        _, records = _records(
            ["workspace", "create", "w", "--project", str(project_dir)], capsys, plain_records
        )

        assert all(record.get("error") != "workspace_path_whitespace" for record in records)
