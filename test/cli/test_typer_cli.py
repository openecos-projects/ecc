import json
import re
import sys
from importlib import metadata

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.core.inputs import OutputOptions, ProjectOptions
from chipcompiler.cli.core.invocation import execute_command
from chipcompiler.cli.core.types import CommandResult


def test_root_help_returns_zero_and_lists_commands(capsys):
    rc = cli_main.run(["--help"])

    out = capsys.readouterr().out
    assert rc == 0
    for command in (
        "init",
        "check",
        "run",
        "status",
        "log",
        "config",
        "doctor",
        "defview",
        "chipview",
        "gdsview",
        "param",
        "macro",
        "pdk",
        "project",
        "workspace",
        "signoff",
        "report",
    ):
        assert command in out
        for removed_command in ("metrics", "artifacts"):
            assert removed_command not in out


def test_root_help_lists_doc_right_after_version(capsys):
    rc = cli_main.run(["--help"])

    out = capsys.readouterr().out
    assert rc == 0
    # Command rows look like "│ <name>   <help>"; wrapped help lines start
    # with whitespace after the border and never match this pattern.
    order = [
        match.group(1)
        for line in out.splitlines()
        if (match := re.match(r"^│ (\w[\w-]*)  +\S", line))
    ]
    assert order[:5] == ["version", "doc", "defview", "chipview", "gdsview"]
    assert order[-2:] == ["diagnose", "mcp"]


def test_root_version_returns_single_line(capsys):
    rc = cli_main.run(["--version"])

    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("ecc ")
    assert out.endswith("\n")
    assert len(out.splitlines()) == 1


def test_version_command_returns_stable_text_lines(monkeypatch, capsys):
    monkeypatch.setattr(
        "chipcompiler.cli.app.tool_versions",
        lambda: {"yosys": "0.68", "sizer": "not installed", "klayout": "0.30.2"},
    )

    rc = cli_main.run(["version"])

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert len(lines) == 7
    assert lines[0].startswith("ecc ")
    assert lines[1].startswith("dreamplace ")
    assert lines[2].startswith("ecc_tools ")
    assert lines[3] == "runtime ECC CLI"
    assert lines[4] == "yosys 0.68"
    assert lines[5] == "sizer not installed"
    assert lines[6] == "klayout 0.30.2"


def test_version_command_returns_json_payload(monkeypatch, capsys):
    monkeypatch.setattr(
        "chipcompiler.cli.app.tool_versions",
        lambda: {"yosys": "0.68", "sizer": "unknown", "klayout": "not installed"},
    )

    rc = cli_main.run(["version", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert set(data) == {
        "schema_version",
        "runtime",
        "ecc",
        "dreamplace",
        "ecc_tools",
        "cli_contract",
        "workspace_execution_config",
        "build_commit",
        "build_date",
        "tools",
    }
    assert data["schema_version"] == 2
    assert data["cli_contract"] == 1
    assert data["runtime"] == "ECC CLI"
    assert data["tools"] == {"yosys": "0.68", "sizer": "unknown", "klayout": "not installed"}


def test_version_payload_reports_stamped_build_identity(monkeypatch, capsys):
    monkeypatch.setattr(
        "chipcompiler.cli.app.tool_versions",
        lambda: {"yosys": "0.68", "sizer": "unknown", "klayout": "not installed"},
    )
    import types

    stamp = types.ModuleType("chipcompiler._build_info")
    stamp.__dict__.update(
        BUILD_COMMIT="27084f4779d7e8ddb69ea9c25f9c116aaaab29c7",
        BUILD_DATE="20261012",
    )
    monkeypatch.setitem(sys.modules, "chipcompiler._build_info", stamp)

    rc = cli_main.run(["version", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["build_commit"] == "27084f4779d7e8ddb69ea9c25f9c116aaaab29c7"
    assert data["build_date"] == "20261012"


def test_version_metadata_missing_uses_unknown(monkeypatch, capsys):
    def missing_version(distribution):
        raise metadata.PackageNotFoundError(distribution)

    monkeypatch.setattr("chipcompiler.cli.core.version_info.metadata.version", missing_version)
    monkeypatch.setattr(
        "chipcompiler.cli.core.version_info.build_identity",
        lambda: (None, None),
    )
    monkeypatch.setattr("chipcompiler.__version__", "source-fallback")
    monkeypatch.setattr(
        "chipcompiler.cli.app.tool_versions",
        lambda: {"yosys": "0.68", "sizer": "unknown", "klayout": "not installed"},
    )

    rc = cli_main.run(["version", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data == {
        "schema_version": 2,
        "runtime": "ECC CLI",
        "ecc": "source-fallback",
        "dreamplace": "unknown",
        "ecc_tools": "unknown",
        "cli_contract": 1,
        "workspace_execution_config": 1,
        "build_commit": None,
        "build_date": None,
        "tools": {"yosys": "0.68", "sizer": "unknown", "klayout": "not installed"},
    }


def test_param_help_returns_zero_and_lists_subcommands(capsys):
    rc = cli_main.run(["param", "--help"])

    out = capsys.readouterr().out
    assert rc == 0
    for command in ("list", "show", "set", "unset", "diff"):
        assert command in out


def test_project_help_returns_zero_and_lists_subcommands(capsys):
    rc = cli_main.run(["project", "--help"])

    out = capsys.readouterr().out
    assert rc == 0
    for command in ("set", "unset", "add", "remove", "show", "doctor"):
        assert command in out


def test_unknown_command_returns_nonzero_without_system_exit(capsys):
    rc = cli_main.run(["missing-command"])

    assert rc != 0
    assert "No such command" in capsys.readouterr().err


@pytest.mark.parametrize("command", ("metrics", "artifacts"))
def test_removed_commands_return_unknown_command(command, capsys):
    rc = cli_main.run([command])

    assert rc != 0
    assert "No such command" in capsys.readouterr().err


def test_invalid_option_returns_nonzero_without_system_exit(capsys):
    rc = cli_main.run(["status", "--missing-option"])

    assert rc != 0
    assert "No such option" in capsys.readouterr().err


def test_config_without_resolved_reaches_the_config_handler(tmp_path, capsys, plain_records):
    project = tmp_path / "project"
    project.mkdir()

    rc = cli_main.run(["config", "--project", str(project), "--plain"])

    assert rc == 1
    assert plain_records(capsys.readouterr().out)[0]["error"] == "missing_config"


def test_removed_config_resolved_option_returns_unknown_option(capsys):
    rc = cli_main.run(["config", "--resolved"])

    assert rc != 0
    assert "No such option" in capsys.readouterr().err


def test_removed_signoff_report_command_returns_unknown_command(capsys):
    rc = cli_main.run(["signoff", "report"])

    assert rc != 0
    assert "No such command" in capsys.readouterr().err


def test_run_set_remains_repeatable(monkeypatch, tmp_path):
    seen = {}

    monkeypatch.setattr(
        "chipcompiler.cli.core.invocation.resolve_project_dir",
        lambda project: str(tmp_path),
    )

    def fake_run(command_input, ctx):
        seen["input_type"] = type(command_input).__name__
        seen["param_set"] = command_input.param_set
        return CommandResult.ok([{"status": "ok"}])

    monkeypatch.setattr("chipcompiler.cli.command_handlers.project.run", fake_run)

    rc = cli_main.run(["run", "--set", "place.target_density=0.65", "--set", "cts.max_fanout=16"])

    assert rc == 0
    assert seen == {
        "input_type": "RunInput",
        "param_set": ("place.target_density=0.65", "cts.max_fanout=16"),
    }


def test_rpc_routes_through_root_typer(monkeypatch):
    seen = {}

    def fake_invoke(argv):
        seen["argv"] = argv
        return 17

    monkeypatch.setattr("chipcompiler.cli.app.invoke_typer_app", fake_invoke)

    rc = cli_main.run(["rpc", "serve", "--stdio"])

    assert rc == 17
    assert seen["argv"] == ["rpc", "serve", "--stdio"]


def test_run_default_argv_uses_sys_argv(monkeypatch):
    seen = {}

    def fake_invoke(argv):
        seen["argv"] = argv
        return 17

    monkeypatch.setattr(cli_main.sys, "argv", ["ecc", "rpc", "serve", "--stdio"])
    monkeypatch.setattr("chipcompiler.cli.app.invoke_typer_app", fake_invoke)

    rc = cli_main.run()

    assert rc == 17
    assert seen["argv"] == ["rpc", "serve", "--stdio"]


def test_main_exits_with_run_code(monkeypatch):
    seen = {}

    def fake_invoke(argv):
        seen["argv"] = argv
        return 17

    monkeypatch.setattr(cli_main.sys, "argv", ["ecc", "rpc", "serve", "--stdio"])
    monkeypatch.setattr("chipcompiler.cli.app.invoke_typer_app", fake_invoke)

    try:
        cli_main.main()
    except SystemExit as exc:
        code = exc.code
    else:
        raise AssertionError("main() did not exit")

    assert code == 17
    assert seen["argv"] == ["rpc", "serve", "--stdio"]


def test_old_top_level_workspace_form_is_root_parser_error(capsys):
    rc = cli_main.run(["--workspace", "gcd", "--rtl", "gcd.v"])

    assert rc != 0
    assert "no such option" in capsys.readouterr().err.lower()


def test_run_workspace_flag_reaches_workspace_validation(capsys):
    rc = cli_main.run(["run", "--workspace", "gcd/rtl"])

    assert rc != 0
    assert "invalid_workspace" in capsys.readouterr().out


def test_status_command_handler_still_returns_command_result(
    monkeypatch, tmp_path, capsys, plain_records
):
    monkeypatch.setattr(
        "chipcompiler.cli.core.invocation.resolve_project_dir",
        lambda project: str(tmp_path),
    )

    def fake_status(command_input, ctx):
        return CommandResult.ok([{"command": "status", "status": "ok"}])

    monkeypatch.setattr("chipcompiler.cli.command_handlers.inspect.status", fake_status)

    rc = cli_main.run(["status", "--plain"])

    assert rc == 0
    assert plain_records(capsys.readouterr().out) == [{"command": "status", "status": "ok"}]


def test_param_callback_passes_typed_input(monkeypatch, tmp_path, capsys, plain_records):
    seen = {}
    monkeypatch.setattr(
        "chipcompiler.cli.core.invocation.resolve_project_dir",
        lambda project: str(tmp_path),
    )

    def fake_show(command_input, ctx):
        seen["input_type"] = type(command_input).__name__
        seen["key"] = command_input.key
        seen["project"] = command_input.project.project
        return CommandResult.ok([{"param": command_input.key}])

    monkeypatch.setattr("chipcompiler.cli.commands.param.param_show_handler", fake_show)

    rc = cli_main.run(["param", "show", "place.target_density", "--project", "gcd", "--plain"])

    assert rc == 0
    assert plain_records(capsys.readouterr().out) == [{"param": "place.target_density"}]
    assert seen == {
        "input_type": "ParamShowInput",
        "key": "place.target_density",
        "project": "gcd",
    }


def test_execute_command_uses_renderer_registry(monkeypatch, tmp_path, capsys):
    from dataclasses import dataclass

    import typer

    from chipcompiler.cli.core.types import OutputMode

    @dataclass(frozen=True)
    class DummyInput:
        output: OutputOptions
        project: ProjectOptions

    def fake_resolve_project_dir(project):
        return str(tmp_path)

    def fake_handler(command_input, ctx):
        return CommandResult.ok([{"status": "ok"}])

    def fake_renderer(result, ctx, command_input, color):
        print(f"registry:{ctx.output_mode.value}:{result.records[0]['status']}")

    monkeypatch.setattr(
        "chipcompiler.cli.core.invocation.resolve_project_dir",
        fake_resolve_project_dir,
    )
    monkeypatch.setitem(
        __import__("chipcompiler.cli.rendering.renderers", fromlist=["RENDERERS"]).RENDERERS,
        ("custom", OutputMode.TEXT),
        fake_renderer,
    )

    rc = cli_main.run(["status", "--help"])
    assert rc == 0
    capsys.readouterr()

    with pytest.raises(typer.Exit) as exited:
        execute_command(
            "status",
            DummyInput(output=OutputOptions(), project=ProjectOptions()),
            fake_handler,
            render_key="custom",
        )
    assert exited.value.exit_code == 0

    assert capsys.readouterr().out.strip() == "registry:text:ok"


class TestEdgeCases:
    def test_no_command_returns_nonzero(self, capsys):
        rc = cli_main.run([])
        assert rc == 1


def test_flow_list_supports_json_output(capsys):
    rc = cli_main.run(["flow", "list", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data
    assert all(record["record"] == "flow_step" for record in data)


def test_flow_list_rejects_plain_and_json_together(capsys):
    rc = cli_main.run(["flow", "list", "--plain", "--json"])

    captured = capsys.readouterr()
    assert rc != 0
    assert "cannot be used together" in captured.err


def test_flow_show_returns_one_flow_as_json(capsys):
    rc = cli_main.run(["flow", "show", "rtl2gds", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data
    assert {record["flow_id"] for record in data} == {"rtl2gds"}


def test_flow_show_plain_matches_flow_list_line_records(capsys):
    rc = cli_main.run(["flow", "list", "--plain"])
    list_lines = capsys.readouterr().out.splitlines()
    assert rc == 0

    rc = cli_main.run(["flow", "show", "rtl2gds", "--plain"])
    show_lines = capsys.readouterr().out.splitlines()
    assert rc == 0

    assert show_lines
    assert show_lines == [line for line in list_lines if " flow_id=rtl2gds " in line]
    assert all("=True" not in line and "=False" not in line for line in show_lines)


def test_flow_show_plain_unknown_flow_keeps_stdout_clean(capsys):
    rc = cli_main.run(["flow", "show", "no-such-flow", "--plain"])

    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "unknown_flow" in captured.err


def test_flow_validate_returns_validation_records(capsys):
    rc = cli_main.run(["flow", "validate", "--flow", "rtl2gds", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data[0]["record"] == "flow_validation"
    assert data[0]["status"] == "valid"
    assert data[0]["flow_id"] == "rtl2gds"
    assert data[0]["step_count"] > 0


@pytest.mark.parametrize("command", [["check"], ["process", "inspect"]])
def test_check_and_process_inspect_accept_json(command, capsys, tmp_path, monkeypatch):
    """Both commands accept --json consistently with sibling commands."""
    monkeypatch.chdir(tmp_path)

    rc = cli_main.run([*command, "--json"])

    captured = capsys.readouterr()
    assert rc != 2, captured.err
    assert "No such option" not in captured.err
    assert json.loads(captured.out)  # records, even for an error, are valid JSON


@pytest.mark.parametrize("command", [["check"], ["process", "inspect"]])
def test_check_and_process_inspect_reject_plain_with_json(command, capsys):
    rc = cli_main.run([*command, "--plain", "--json"])

    assert rc != 0
    assert "cannot be used together" in capsys.readouterr().err


def test_signoff_check_help_documents_exit_codes():
    from typer.testing import CliRunner

    from chipcompiler.cli.app import app

    result = CliRunner().invoke(app, ["signoff", "check", "--help"], terminal_width=200)

    assert "6 = a required gate failed" in " ".join(result.output.split())
    assert "7 = a required gate is unknown" in " ".join(result.output.split())


def test_mcp_passthrough_uses_stdio_flags(monkeypatch):
    args = []

    def capture(argv):
        args.extend(argv)
        return 7

    monkeypatch.setattr("ecc_agent.main.run_mcp", capture)
    assert cli_main.run(["mcp", "--probe-tools", "--policy", "read-only"]) == 7
    assert args == ["--probe-tools", "--policy", "read-only"]


def test_param_catalog_json_has_typed_metadata(tmp_path, capsys):
    assert cli_main.run(["param", "list", "--all", "--json", "--project", str(tmp_path)]) == 0
    rows = json.loads(capsys.readouterr().out)
    fanout = next(row for row in rows if row["param"] == "cts.max_fanout")
    assert {
        "param",
        "group",
        "type",
        "default",
        "range",
        "choices",
        "unit",
        "applies",
        "step_scoped",
        "description",
        "current_value",
        "source",
    } <= fanout.keys()
    assert isinstance(fanout["range"], list)
