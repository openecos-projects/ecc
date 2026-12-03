import json

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.inspection.config_view import build_project_config_items
from chipcompiler.cli.project.config import load_project_config
from chipcompiler.project.manifest_write import manifest_workspace_entry


def test_config_handles_policy_only_manifest_flow_and_invalid_flow_settings(
    tmp_path, capsys, mock_pdk_validation, plain_records
):
    mock_pdk_validation()
    project = tmp_path / "manifest_proj"
    assert cli_main.run(["init", str(project)]) == 0
    capsys.readouterr()
    manifest_path = project / "project.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["workspaces"] = [
        manifest_workspace_entry(
            "baseline",
            name="baseline",
            workspace_path=str(project / "baseline"),
            start_step="synthesis",
            end_step="harden",
            status="active",
            now="2026-12-01T00:00:00Z",
        )
    ]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # Policy-only flow_config without start_step/end_step must not crash with KeyError.
    (project / "ecc.toml").write_text(
        '[design]\nname = "gcd"\ntop = "gcd"\nrtl = []\n\n[pdk]\nname = "ics55"\nroot = ""\n\n'
        "[flow]\nno_clock = true\n",
        encoding="utf-8",
    )
    cfg = load_project_config(str(project / "ecc.toml"))
    items, exit_code = build_project_config_items(
        str(project),
        str(project / "baseline"),
        project=str(project),
        run_id="baseline",
        resolved=(cfg, {"no_clock": True}),
    )
    assert exit_code == 0
    assert any(item.get("key") == "flow.preset" for item in items)

    # Invalid flow.max_parallel_steps must return structured invalid_config instead of traceback.
    (project / "ecc.toml").write_text(
        '[design]\nname = "gcd"\ntop = "gcd"\nrtl = []\n\n[pdk]\nname = "ics55"\nroot = ""\n\n'
        '[flow]\npreset = "rtl2gds"\nmax_parallel_steps = 0\n',
        encoding="utf-8",
    )
    assert cli_main.run(["config", "--project", str(project), "--plain"]) == 1
    errors = plain_records(capsys.readouterr().out)
    assert errors[0]["error"] == "invalid_config"

    # Non-list flow.insert_steps on a manifest-backed project must return invalid_config.
    (project / "ecc.toml").write_text(
        '[design]\nname = "gcd"\ntop = "gcd"\nrtl = []\n\n[pdk]\nname = "ics55"\nroot = ""\n\n'
        '[flow]\npreset = "rtl2gds"\ninsert_steps = 1\n',
        encoding="utf-8",
    )
    assert cli_main.run(["config", "--project", str(project), "--plain"]) == 1
    errors = plain_records(capsys.readouterr().out)
    assert errors[0]["error"] == "invalid_config"

    # Non-list flow.skip_steps on a manifest-backed project must never raise TypeError
    # or coerce 0 -> [] / "emir" -> ['e', 'm', 'i', 'r'].
    for raw_toml, expected_value in (("1", "1"), ("0", "0"), ('"emir"', "emir")):
        (project / "ecc.toml").write_text(
            '[design]\nname = "gcd"\ntop = "gcd"\nrtl = []\n\n[pdk]\nname = "ics55"\nroot = ""\n\n'
            f'[flow]\npreset = "rtl2gds"\nskip_steps = {raw_toml}\n',
            encoding="utf-8",
        )
        assert cli_main.run(["config", "--project", str(project), "--plain"]) == 0
        skip_row = next(
            row
            for row in plain_records(capsys.readouterr().out)
            if row.get("config") == "flow.skip_steps"
        )
        assert skip_row["value"] == expected_value
        assert cli_main.run(["check", "--project", str(project), "--plain"]) == 1
        capsys.readouterr()
