"""Tests for `ecc workspace create --dry-run` and `ecc rtl import --dry-run`."""

import json

import pytest

from chipcompiler.cli import main as cli_main


def test_workspace_dry_run_create_and_retry(fresh_project, capsys):
    import tomllib

    assert (
        cli_main.run(
            [
                "flow",
                "edit",
                "--project",
                str(fresh_project),
                "--insert",
                "lec@synthesis",
                "--yes",
                "--plain",
            ]
        )
        == 0
    )
    assert (
        cli_main.run(
            [
                "flow",
                "edit",
                "--project",
                str(fresh_project),
                "--remove",
                "lec@synthesis",
                "--max-parallel-steps",
                "3",
                "--yes",
                "--plain",
            ]
        )
        == 0
    )

    path = fresh_project / "ecc.toml"
    original_config = path.read_bytes()
    original_manifest = (fresh_project / "project.json").read_bytes()
    args = [
        "workspace",
        "create",
        "ws_dry_run",
        "--project",
        str(fresh_project),
        "--from",
        "synthesis",
        "--to",
        "pre_floorplan",
        "--command-id",
        "dry-run-test",
        "--json",
    ]
    capsys.readouterr()
    assert cli_main.run([*args, "--dry-run"]) == 0
    planned = json.loads(capsys.readouterr().out)[0]
    assert planned == {
        "record": "workspace_dry_run",
        "steps": ["synthesis", "pre_floorplan"],
        "max_parallel_steps": 3,
    }
    assert path.read_bytes() == original_config
    assert (fresh_project / "project.json").read_bytes() == original_manifest
    assert not (fresh_project / "ws_dry_run").exists()

    assert cli_main.run(args) == 0
    flow = json.loads((fresh_project / "ws_dry_run" / "home" / "flow.json").read_text())
    assert [step["name"] for step in flow["steps"]] == planned["steps"]
    config = tomllib.loads(path.read_text())["flow"]
    assert "insert_steps" not in config
    assert config["max_parallel_steps"] == 3
    assert cli_main.run(args) == 0


def test_workspace_dry_run_rejects_occupied_target_and_allows_empty_explicit(fresh_project, capsys):
    occupied = fresh_project / "occupied"
    occupied.mkdir()
    (occupied / "notes.txt").write_text("existing user note\n")

    for selector in (occupied.name, str(occupied)):
        capsys.readouterr()
        assert (
            cli_main.run(
                [
                    "workspace",
                    "create",
                    selector,
                    "--project",
                    str(fresh_project),
                    "--dry-run",
                    "--json",
                ]
            )
            == 1
        )
        (record,) = json.loads(capsys.readouterr().out)
        assert record["kind"] == "error"
        assert record["error"] == "run_exists"

    empty = fresh_project / "empty_explicit"
    empty.mkdir()
    capsys.readouterr()
    assert (
        cli_main.run(
            [
                "workspace",
                "create",
                str(empty),
                "--project",
                str(fresh_project),
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    planned = json.loads(capsys.readouterr().out)[0]
    assert planned["record"] == "workspace_dry_run"


@pytest.mark.parametrize("explicit", [False, True])
def test_workspace_dry_run_rejects_symlink_target(fresh_project, explicit):
    empty = fresh_project / "empty"
    empty.mkdir()
    link = fresh_project / "linked"
    link.symlink_to(empty, target_is_directory=True)
    assert (
        cli_main.run(
            [
                "workspace",
                "create",
                str(link) if explicit else link.name,
                "--project",
                str(fresh_project),
                "--dry-run",
            ]
        )
        == 1
    )
    assert link.is_symlink() and list(empty.iterdir()) == []


def test_workspace_dry_run_rejects_registered_workspace_with_missing_dir(fresh_project, capsys):
    args = [
        "workspace",
        "create",
        "registered",
        "--project",
        str(fresh_project),
        "--json",
    ]
    assert cli_main.run(args) == 0
    workspace = fresh_project / "registered"
    workspace.rename(fresh_project.parent / "moved")
    capsys.readouterr()
    assert cli_main.run([*args, "--dry-run"]) == 1
    assert json.loads(capsys.readouterr().out) == [
        {
            "kind": "error",
            "error": "run_exists",
            "workspace_id": "registered",
            "workspace": str(workspace),
            "reason": "Workspace already registered: registered",
        }
    ]


def test_rtl_import_dry_run_validates_without_writing(fresh_project, tmp_path, capsys):
    source = tmp_path / "top.v"
    source.write_text("module gcd; endmodule\n")
    config_path = fresh_project / "ecc.toml"
    manifest_path = fresh_project / "project.json"
    original_config = config_path.read_bytes()
    original_manifest = manifest_path.read_bytes()

    capsys.readouterr()
    assert (
        cli_main.run(
            [
                "rtl",
                "import",
                "--project",
                str(fresh_project),
                "--verilog",
                str(source),
                "--dry-run",
                "--plain",
            ]
        )
        == 0
    )
    assert "status=rtl_validated" in capsys.readouterr().out
    assert not (fresh_project / "rtl" / "top.v").exists()
    assert config_path.read_bytes() == original_config
    assert manifest_path.read_bytes() == original_manifest

    # Duplicate basenames fail in dry-run too.
    other = tmp_path / "other" / "top.v"
    other.parent.mkdir()
    other.write_text("module gcd; endmodule\n")
    capsys.readouterr()
    assert (
        cli_main.run(
            [
                "rtl",
                "import",
                "--project",
                str(fresh_project),
                "--verilog",
                str(source),
                "--verilog",
                str(other),
                "--dry-run",
                "--plain",
            ]
        )
        == 1
    )
    assert "error=rtl_target_collision" in capsys.readouterr().out

    # Existing target fails in dry-run without overwriting.
    target = fresh_project / "rtl" / "top.v"
    target.parent.mkdir(exist_ok=True)
    target.write_text("existing\n")
    capsys.readouterr()
    assert (
        cli_main.run(
            [
                "rtl",
                "import",
                "--project",
                str(fresh_project),
                "--verilog",
                str(source),
                "--dry-run",
                "--plain",
            ]
        )
        == 1
    )
    assert "error=rtl_target_exists" in capsys.readouterr().out
    assert target.read_text() == "existing\n"


def test_workspace_dry_run_allows_virgin_project_without_manifest(fresh_project, capsys):
    manifest_path = fresh_project / "project.json"
    manifest_path.unlink()

    capsys.readouterr()
    assert (
        cli_main.run(
            [
                "workspace",
                "create",
                "ws_virgin",
                "--project",
                str(fresh_project),
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    (planned,) = json.loads(capsys.readouterr().out)
    assert planned["record"] == "workspace_dry_run"
    assert planned["steps"]
    assert not manifest_path.exists()
    assert not (fresh_project / "ws_virgin").exists()


def _assert_dry_run_matches_create(project, capsys, workspace):
    manifest = (project / "project.json").read_bytes()
    args = ["workspace", "create", workspace, "--project", str(project), "--json"]

    capsys.readouterr()
    dry_run_code = cli_main.run([*args, "--dry-run"])
    dry_run_records = json.loads(capsys.readouterr().out)
    assert (project / "project.json").read_bytes() == manifest
    assert not (project / workspace).exists()

    assert cli_main.run(args) == dry_run_code != 0
    assert json.loads(capsys.readouterr().out) == dry_run_records
    return dry_run_records


def test_workspace_dry_run_reports_preflight_failure_like_create(
    fresh_project, monkeypatch, capsys
):
    from chipcompiler.cli.inspection.env_probe import FAIL, ProbeResult

    monkeypatch.setattr(
        "chipcompiler.cli.inspection.env_probe.probe_environment",
        lambda components, **_kwargs: [ProbeResult("yosys", FAIL, remediation="install Yosys")],
    )

    records = _assert_dry_run_matches_create(fresh_project, capsys, "ws_missing_tool")
    assert records[0]["error"] == "env_not_ready"


def test_workspace_dry_run_checks_pdk_files_like_create(fresh_project, tmp_path, capsys):
    import tomllib

    config = fresh_project / "ecc.toml"
    pdk_root = tomllib.loads(config.read_text())["pdk"]["root"]
    config.write_text(config.read_text().replace(pdk_root, str(tmp_path / "missing_pdk")))

    records = _assert_dry_run_matches_create(fresh_project, capsys, "ws_missing_pdk")
    assert records[0]["error"] == "config_error"
