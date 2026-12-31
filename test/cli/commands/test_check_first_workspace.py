"""`ecc check` on a project that has no workspace yet (#463)."""

import json
from pathlib import Path

from chipcompiler.cli import main as cli_main


class TestCheckBeforeTheFirstWorkspace:
    """`ecc init` hints `ecc check`, and the first workspace only comes with `ecc run`."""

    @staticmethod
    def _new_project(tmp_path, monkeypatch, *, with_rtl=True, with_pdk=True):
        monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
        project_dir = tmp_path / "project"
        assert cli_main.run(["init", str(project_dir)]) == 0
        assert (
            cli_main.run(
                ["project", "set", "design.rtl", "project.v", "--project", str(project_dir)]
            )
            == 0
        )
        if with_rtl:
            (project_dir / "project.v").write_text("module project(input clk); endmodule\n")
        if with_pdk:
            pdk = tmp_path / "pdk"
            pdk.mkdir()
            (pdk / "VERSION").write_text("ics55-v2\n")
            monkeypatch.setenv("ECC_PDK_ROOT", str(pdk))
            monkeypatch.setattr(
                "chipcompiler.cli.project.config._validate_pdk_contents",
                lambda name, root, overrides=None: None,
            )
        return project_dir

    @staticmethod
    def _check(project_dir, capsys, plain_records, *extra):
        capsys.readouterr()
        rc = cli_main.run(["check", "--project", str(project_dir), *extra, "--plain"])
        return rc, plain_records(capsys.readouterr().out)

    def test_check_validates_a_project_that_has_no_workspace(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = self._new_project(tmp_path, monkeypatch)
        manifest = (project_dir / "project.json").read_text()

        rc, records = self._check(project_dir, capsys, plain_records)

        assert rc == 0
        assert (records[0]["status"], records[0]["workspace"]) == ("checked", "default")
        assert (records[1]["check"], records[1]["status"]) == ("rtl", "pass")
        # A check does not create or declare anything.
        assert (project_dir / "project.json").read_text() == manifest
        assert json.loads(manifest)["workspaces"] == []
        assert not (project_dir / "default").exists()

    def test_check_from_inside_a_project_that_has_no_workspace(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = self._new_project(tmp_path, monkeypatch)
        monkeypatch.chdir(project_dir)
        capsys.readouterr()

        rc = cli_main.run(["check", "--plain"])

        assert rc == 0
        assert plain_records(capsys.readouterr().out)[0]["status"] == "checked"

    def test_check_reports_the_missing_rtl_of_a_new_project(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = self._new_project(tmp_path, monkeypatch, with_rtl=False)

        rc, records = self._check(project_dir, capsys, plain_records)

        assert rc == 1
        assert [(r.get("check"), r.get("status"), r.get("path")) for r in records] == [
            ("rtl", "fail", "project.v")
        ]

    def test_check_reports_the_missing_pdk_of_a_new_project(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = self._new_project(tmp_path, monkeypatch, with_pdk=False)

        rc, records = self._check(project_dir, capsys, plain_records)

        assert rc == 1
        assert "pdk.root is required" in [r.get("reason") for r in records]
        assert all(r.get("error") != "workspace_required" for r in records)

    def test_an_unknown_workspace_is_still_rejected(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = self._new_project(tmp_path, monkeypatch)

        rc, records = self._check(project_dir, capsys, plain_records, "--workspace", "default")

        assert rc == 1
        assert records[0]["error"] == "workspace_not_declared"

    def test_commands_that_need_a_workspace_still_ask_for_one(
        self, tmp_path, monkeypatch, capsys, plain_records
    ):
        project_dir = self._new_project(tmp_path, monkeypatch)
        capsys.readouterr()

        rc = cli_main.run(["status", "--project", str(project_dir), "--plain"])

        assert rc == 1
        assert plain_records(capsys.readouterr().out)[0]["error"] == "workspace_required"


def test_check_requires_rtl_only_for_synthesis_entry(
    create_cli_project, mock_pdk_validation, capsys
):
    mock_pdk_validation()
    project = Path(create_cli_project())
    config = project / "ecc.toml"
    config.write_text(config.read_text().replace('rtl = ["rtl/gcd.v"]', "rtl = []"))
    command = ["check", "--project", str(project), "--json"]
    assert cli_main.run(command) == 1
    failure = json.loads(capsys.readouterr().out)[0]
    assert failure["reason"] == "step_input_missing: synthesis requires design.rtl"

    config.write_text(
        config.read_text().replace("rtl = []", 'netlist = "rtl/gcd.v"')
        + 'skip_steps = ["synthesis", "emir"]\n'
    )
    assert cli_main.run(command) == 0


def test_check_warns_about_unset_emir_only_when_selected(
    create_cli_project, mock_pdk_validation, capsys
):
    mock_pdk_validation()
    project = Path(create_cli_project())
    config = project / "ecc.toml"
    original = config.read_text()

    def warnings():
        assert cli_main.run(["check", "--project", str(project), "--json"]) == 0
        records = json.loads(capsys.readouterr().out)
        return [r["reason"] for r in records if r.get("warning") == "emir_technology_missing"]

    (warning,) = warnings()
    assert "ecc param set emir.technology_file_path" in warning
    config.write_text(original + 'skip_steps = ["emir"]\n')
    assert warnings() == []
    technology = project / "process.tech"
    technology.touch()
    config.write_text(original + f'\n[params.emir]\ntechnology_file_path = "{technology}"\n')
    assert warnings() == []
