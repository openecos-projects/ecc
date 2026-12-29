import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.project.project_application import apply_project_with_config
from chipcompiler.project.registration.errors import ProjectApplicationError

SIZING = "placement:place.sizing_parameterization"


def test_unsupported_optimization_edits_leave_project_unchanged(
    ready_project, capsys, plain_records
):
    key = "legalization.cell_padding_sites"
    config = ready_project / "ecc.toml"
    before = config.read_bytes()
    target = ["--project", str(ready_project), "--plain"]
    capsys.readouterr()
    for command in (["set", key, "3"], ["apply", "--set", f"{key}=3"]):
        assert cli_main.run(["param", *command, *target]) == 1
        assert plain_records(capsys.readouterr().out)[0]["error"] == "unsupported_native_parameter"
        assert config.read_bytes() == before

    with pytest.raises(ProjectApplicationError) as error:
        apply_project_with_config(
            ready_project, sets=(f"{key}=3",), unsets=(), add_rtl=(), remove_rtl=()
        )
    assert (error.value.code, error.value.key) == ("unsupported_native_parameter", key)
    assert config.read_bytes() == before


def test_list_and_show_report_the_placement_default_that_can_be_set(
    ready_project, capsys, plain_records
):
    capsys.readouterr()
    target = ["--project", str(ready_project), "--plain"]
    assert cli_main.run(["param", "show", SIZING, *target]) == 0
    shown = plain_records(capsys.readouterr().out)[0]
    assert cli_main.run(["param", "list", "--step", "placement", *target]) == 0
    listed = next(
        record
        for record in plain_records(capsys.readouterr().out)
        if record["param"] == "place.sizing_parameterization"
    )
    assert (listed["value"], listed["default"]) == (shown["value"], shown["default"])
    assert listed["value"] == listed["default"] == "logits"
    assert cli_main.run(["param", "set", SIZING, listed["default"], *target]) == 0


def test_project_list_displays_effective_placement_override(ready_project, capsys, plain_records):
    target = ["--project", str(ready_project), "--plain"]
    key = "placement:place.target_density"
    assert cli_main.run(["param", "set", key, "0.55", *target]) == 0
    capsys.readouterr()
    assert cli_main.run(["param", "list", *target]) == 0
    row = next(
        record for record in plain_records(capsys.readouterr().out) if record["param"] == key
    )
    assert row["value"] == "0.55"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (SIZING, "unknown"),
        ("placement:place.timing_opt_max_windows", "6"),
        ("placement:place.timing_opt_sizing_rounds", "11"),
        ("placement:place.timing_placement_carrier", "unknown"),
        ("placement:place.buffering_candidate_drive_type_mode", "unknown"),
    ],
)
def test_incompatible_placement_values_leave_project_unchanged(
    ready_project, capsys, plain_records, key, value
):
    config = ready_project / "ecc.toml"
    before = config.read_bytes()
    capsys.readouterr()

    result = cli_main.run(["param", "set", key, value, "--project", str(ready_project), "--plain"])

    assert result == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "invalid_value"
    assert config.read_bytes() == before


def test_bulk_edit_and_run_use_the_same_placement_profile(ready_project, capsys, plain_records):
    target = ["--project", str(ready_project), "--plain"]
    config = ready_project / "ecc.toml"
    before = config.read_bytes()
    for command in (["param", "apply"], ["run", "--workspace", "trial"]):
        capsys.readouterr()
        assert cli_main.run([*command, "--set", "placement:place.start_iter=3", *target]) == 1
        errors = plain_records(capsys.readouterr().out)
        assert any(
            "unsupported parameter 'place.start_iter' for ecc-placeopt" in r["reason"]
            for r in errors
        )
        assert config.read_bytes() == before
        assert not (ready_project / "trial").exists()
