import pytest

from chipcompiler.cli import main as cli_main


def test_param_list_synthesis_includes_global_parameters(
    capsys, create_cli_project, plain_records, synthesis_parameter_ids
):
    project_dir = create_cli_project()
    rc = cli_main.run(["param", "list", "--step", "synthesis", "--project", project_dir, "--plain"])

    assert rc == 0
    assert [
        record["param"] for record in plain_records(capsys.readouterr().out)
    ] == synthesis_parameter_ids


def test_param_list_floorplan_alias_matches_pre_floorplan(capsys, create_cli_project):
    args = ["param", "list", "--project", create_cli_project(), "--plain", "--step"]

    assert cli_main.run([*args, "pre_floorplan"]) == 0
    expected = capsys.readouterr().out
    assert "floorplan.core_util" in expected
    assert cli_main.run([*args, "floorplan"]) == 0
    assert capsys.readouterr().out == expected


def test_param_set_rejects_parameter_outside_project_flow(
    tmp_path, capsys, create_cli_project, plain_records
):
    project_dir = create_cli_project()
    config_path = tmp_path / "gcd" / "ecc.toml"
    config_path.write_text(
        config_path.read_text().replace('preset = "rtl2gds"', 'preset = "syn_sta"')
    )

    rc = cli_main.run(
        [
            "param",
            "set",
            "placement:place.target_density",
            "0.65",
            "--project",
            project_dir,
            "--plain",
        ]
    )

    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "parameter_not_in_flow"
    assert "target_density" not in config_path.read_text()


@pytest.mark.parametrize(
    ("preset", "step"),
    [("synthesis_lec", "floorplan"), ("synthesis_lec", "emir"), ("syn_sta", "emir")],
)
def test_param_list_excludes_steps_absent_from_selected_flow(
    tmp_path, capsys, create_cli_project, preset, step
):
    project_dir = create_cli_project()
    config_path = tmp_path / "gcd" / "ecc.toml"
    config_path.write_text(
        config_path.read_text().replace('preset = "rtl2gds"', f'preset = "{preset}"')
    )

    rc = cli_main.run(["param", "list", "--step", step, "--project", project_dir, "--plain"])

    assert rc == 0
    assert capsys.readouterr().out == ""


def test_param_list_default_excludes_explicit_absent_step_parameters(
    tmp_path, capsys, create_cli_project, plain_records
):
    project_dir = create_cli_project()
    config_path = tmp_path / "gcd" / "ecc.toml"
    config_path.write_text(
        config_path.read_text().replace('preset = "rtl2gds"', 'preset = "synthesis_lec"')
        + "\n[params.step.placement.place]\ntarget_density = 0.65\n"
    )

    rc = cli_main.run(["param", "list", "--project", project_dir, "--plain"])

    assert rc == 0
    assert all(
        record["param"] != "place.target_density"
        for record in plain_records(capsys.readouterr().out)
    )


@pytest.mark.parametrize("bad_step", ["nonexistent_step", "init", "rtl2gds", "lec@bogus"])
def test_param_list_rejects_unknown_step_on_project_scope(
    capsys, create_cli_project, plain_records, bad_step
):
    project_dir = create_cli_project()

    rc = cli_main.run(["param", "list", "--step", bad_step, "--project", project_dir, "--plain"])

    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0] == {
        "kind": "error",
        "error": "unknown_step",
        "step": bad_step,
    }


def test_param_list_accepts_canonical_inserted_step_on_project_scope(
    tmp_path, capsys, create_cli_project
):
    project_dir = create_cli_project()
    config_path = tmp_path / "gcd" / "ecc.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '\ninsert_steps = ["lec@cts"]\n',
        encoding="utf-8",
    )

    rc = cli_main.run(["param", "list", "--step", "lec@cts", "--project", project_dir, "--plain"])

    assert rc == 0
    assert capsys.readouterr().out == ""


def test_param_list_and_edit_include_pdk_parameters(
    tmp_path, capsys, create_cli_project, minimal_ics55_pdk_factory, plain_records
):
    from chipcompiler.cli.command_handlers.param_edit import _row_listed_at, project_rows
    from chipcompiler.cli.core.types import CommandContext, OutputMode
    from chipcompiler.cli.project.config import load_project_config

    pdk_dir = minimal_ics55_pdk_factory(tmp_path / "ics55")
    custom_tech = pdk_dir / "tech" / "custom.lef"
    custom_tech.parent.mkdir(parents=True, exist_ok=True)
    custom_tech.write_text("VERSION 5.8 ;\n", encoding="utf-8")
    project_dir = create_cli_project()
    config_path = tmp_path / "gcd" / "ecc.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace('preset = "rtl2gds"', 'preset = "syn_sta"')
        + '\n[pdk.overrides]\ntech = "tech/custom.lef"\n',
        encoding="utf-8",
    )

    # Bare list includes only explicitly overridden pdk.* keys.
    assert cli_main.run(["param", "list", "--project", project_dir, "--plain"]) == 0
    bare_ids = {record["param"] for record in plain_records(capsys.readouterr().out)}
    assert "pdk.tech" in bare_ids
    assert "pdk.lefs" not in bare_ids

    # --all and --step pdk list the full pdk.* set even on a synthesis-only preset.
    assert (
        cli_main.run(["param", "list", "--step", "pdk", "--project", project_dir, "--plain"]) == 0
    )
    pdk_step_ids = {record["param"] for record in plain_records(capsys.readouterr().out)}
    assert {
        "pdk.tech",
        "pdk.lefs",
        "pdk.libs",
        "pdk.gds",
        "pdk.mapping_file",
        "pdk.sdc",
        "pdk.spef",
    } <= pdk_step_ids
    assert "design.frequency_mhz" not in pdk_step_ids

    assert cli_main.run(["param", "list", "--all", "--project", project_dir]) == 0
    all_out = capsys.readouterr().out
    assert "pdk.tech" in all_out
    assert "pdk.lefs" in all_out

    # Project param editor includes pdk.* rows under group "pdk" and --step pdk only.
    cfg = load_project_config(str(config_path))
    ctx = CommandContext(
        project_dir=project_dir,
        project=project_dir,
        run_dir="",
        run_id=None,
        config=cfg,
        output_mode=OutputMode.TEXT,
    )
    rows = project_rows(ctx)
    assert isinstance(rows, list)
    pdk_rows = [row.param for row in rows if _row_listed_at(row, "pdk", "synthesis")]
    assert "pdk.tech" in pdk_rows
    assert "pdk.lefs" in pdk_rows
    syn_rows = [row.param for row in rows if _row_listed_at(row, "synthesis", "synthesis")]
    assert "pdk.tech" not in syn_rows

    # When both [params.pdk] and [pdk.overrides] declare the same key, [params.pdk] wins
    # in param list and param edit just as it does during workspace creation.
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "[pdk.overrides]\n", '[pdk.overrides]\nsdc = "b.toml"\n'
        )
        + '\n[params.pdk]\nsdc = "a.toml"\n',
        encoding="utf-8",
    )
    assert (
        cli_main.run(["param", "list", "--step", "pdk", "--project", project_dir, "--plain"]) == 0
    )
    sdc_record = next(
        record for record in plain_records(capsys.readouterr().out) if record["param"] == "pdk.sdc"
    )
    assert sdc_record["value"] == "a.toml"
    cfg_both = load_project_config(str(config_path))
    ctx_both = CommandContext(
        project_dir=project_dir,
        project=project_dir,
        run_dir="",
        run_id=None,
        config=cfg_both,
        output_mode=OutputMode.TEXT,
    )
    rows_both = project_rows(ctx_both)
    assert isinstance(rows_both, list)
    sdc_row = next(row for row in rows_both if row.param == "pdk.sdc")
    assert sdc_row.value == "a.toml"

    # Saving an edit through param set/apply clears the shadowing [params.pdk] entry so
    # reloading the list/editor and workspace creation all observe the newly saved value.
    from chipcompiler.cli.project.timing_inputs import effective_timing_input

    (tmp_path / "gcd" / "c.toml").write_text("", encoding="utf-8")
    assert (
        cli_main.run(["param", "set", "pdk.sdc", "c.toml", "--project", project_dir, "--plain"])
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main.run(["param", "list", "--step", "pdk", "--project", project_dir, "--plain"]) == 0
    )
    reloaded = next(
        record for record in plain_records(capsys.readouterr().out) if record["param"] == "pdk.sdc"
    )
    assert reloaded["value"] == "c.toml"
    cfg_after = load_project_config(str(config_path))
    assert effective_timing_input(cfg_after) == "c.toml"
    rows_after = project_rows(
        CommandContext(
            project_dir=project_dir,
            project=project_dir,
            run_dir="",
            run_id=None,
            config=cfg_after,
            output_mode=OutputMode.TEXT,
        )
    )
    assert isinstance(rows_after, list)
    assert next(row for row in rows_after if row.param == "pdk.sdc").value == "c.toml"
    assert cli_main.run(["param", "unset", "pdk.sdc", "--project", project_dir, "--plain"]) == 0
    capsys.readouterr()
    assert effective_timing_input(load_project_config(str(config_path))) is None


def test_param_apply_clears_shadowing_params_pdk_entry(ready_project, capsys, plain_records):
    from chipcompiler.cli.project.config import load_project_config
    from chipcompiler.cli.project.timing_inputs import effective_timing_input

    project = ready_project
    assert cli_main.run(["project", "unset", "design.sdc", "--project", str(project)]) == 0
    config_path = project / "ecc.toml"
    (project / "c.toml").write_text("", encoding="utf-8")
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '\n[pdk.overrides]\nsdc = "b.toml"\n[params.pdk]\nsdc = "a.toml"\n',
        encoding="utf-8",
    )
    capsys.readouterr()

    rc = cli_main.run(
        ["param", "apply", "--set", "pdk.sdc=c.toml", "--project", str(project), "--plain"]
    )
    assert rc == 0, capsys.readouterr().out
    capsys.readouterr()
    assert (
        cli_main.run(["param", "list", "--step", "pdk", "--project", str(project), "--plain"]) == 0
    )
    reloaded = next(
        record for record in plain_records(capsys.readouterr().out) if record["param"] == "pdk.sdc"
    )
    assert reloaded["value"] == "c.toml"
    assert effective_timing_input(load_project_config(str(config_path))) == "c.toml"

    assert (
        cli_main.run(["param", "apply", "--unset", "pdk.sdc", "--project", str(project), "--plain"])
        == 0
    )
    capsys.readouterr()
    assert effective_timing_input(load_project_config(str(config_path))) is None
