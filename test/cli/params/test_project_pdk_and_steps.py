"""`ecc param` on a project: parameters spanning steps, and PDK-specific defaults."""

from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main


class TestProjectParameterPdkAndSteps:
    def test_param_set_accepts_a_parameter_spanning_several_steps(self, create_cli_project, capsys):
        project_dir = create_cli_project()

        rc = cli_main.run(
            [
                "param",
                "set",
                "timing_opt.hold_margin",
                "0.25",
                "--project",
                project_dir,
            ]
        )

        assert rc == 0
        assert (
            "[params.timing_opt]\nhold_margin = 0.25"
            in (Path(project_dir) / "ecc.toml").read_text()
        )

    @pytest.mark.parametrize("step", ["cts", "routing"])
    def test_param_list_step_filter_matches_every_step_a_parameter_names(
        self, create_cli_project, capsys, plain_records, step
    ):
        project_dir = create_cli_project()

        rc = cli_main.run(
            ["param", "list", "--all", "--step", step, "--project", project_dir, "--plain"]
        )

        assert rc == 0
        ids = {record["param"] for record in plain_records(capsys.readouterr().out)}
        assert "timing_opt.hold_margin" in ids
        assert ("legalization.cell_padding_sites" in ids) == (step == "cts")

    def test_param_show_reports_the_selected_macro_engine(
        self, create_cli_project, capsys, plain_records
    ):
        project = create_cli_project()
        args = ["--project", project, "--plain"]
        assert cli_main.run(["param", "set", "macro.engine", "placeopt", *args]) == 0
        capsys.readouterr()

        assert cli_main.run(["param", "show", "macro.engine", *args]) == 0
        (record,) = plain_records(capsys.readouterr().out)
        assert (record["value"], record["choices"], record["applies"]) == (
            "placeopt",
            "ifp, placeopt",
            "pre_floorplan,macro_placement",
        )

    def test_param_show_reports_default_and_choices_for_the_project_pdk(
        self, create_cli_project, capsys, plain_records
    ):
        project_dir = create_cli_project()
        config = Path(project_dir) / "ecc.toml"
        config.write_text(config.read_text().replace('name = "ics55"', 'name = "sg13g2"'))

        rc = cli_main.run(
            ["param", "show", "route.bottom_layer", "--project", project_dir, "--plain"]
        )

        assert rc == 0
        (record,) = plain_records(capsys.readouterr().out)
        assert (record["default"], record["choices"]) == (
            "Metal2",
            "Metal1, Metal2, Metal3, Metal4, Metal5",
        )

    def test_param_show_reports_sg13g2_core_defaults(
        self, create_cli_project, capsys, plain_records
    ):
        project_dir = create_cli_project()
        config = Path(project_dir) / "ecc.toml"
        config.write_text(config.read_text().replace('name = "ics55"', 'name = "sg13g2"'))
        defaults = {}

        for param in ("floorplan.core_util", "floorplan.core_margin"):
            assert cli_main.run(["param", "show", param, "--project", project_dir, "--plain"]) == 0
            (record,) = plain_records(capsys.readouterr().out)
            defaults[param] = record["default"]

        assert defaults == {"floorplan.core_util": "0.65", "floorplan.core_margin": "[17.5, 17.5]"}
