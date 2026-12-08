"""Four small CLI defects (#598)."""

import io

import pytest
from typer.testing import CliRunner

from chipcompiler.cli import main as cli_main
from chipcompiler.cli.app import app
from chipcompiler.cli.project.run_prepare import (
    MAX_WORKSPACE_NAME_BYTES,
    invalid_workspace_name,
)
from chipcompiler.cli.rendering import pretty

LONG = "n" * 300
TOO_LONG = "workspace name is 300 bytes long; at most 200 are allowed"


def _text(render, records):
    buffer = io.StringIO()
    render(records, file=buffer)
    return buffer.getvalue()


class TestParamTextNamesTheFile:
    def test_a_workspace_value_is_not_said_to_be_in_ecc_toml(self):
        record = {
            "param": "cts.max_fanout",
            "value": 48,
            "status": "set",
            "source": "workspace",
            "workspace": "w",
        }

        assert _text(pretty.render_param_set_text, [record]) == (
            "  set cts.max_fanout = 48 (workspace w)\n"
        )

    def test_a_project_value_is_in_ecc_toml(self):
        record = {"param": "cts.max_fanout", "value": 40, "status": "set", "source": "ecc.toml"}

        assert _text(pretty.render_param_set_text, [record]) == (
            "  set cts.max_fanout = 40 (ecc.toml)\n"
        )


def _new_project(tmp_path, monkeypatch):
    monkeypatch.delenv("ECC_PDK_ROOT", raising=False)
    project_dir = tmp_path / "project"
    assert cli_main.run(["init", str(project_dir)]) == 0
    assert (
        cli_main.run(["project", "set", "design.rtl", "project.v", "--project", str(project_dir)])
        == 0
    )
    (project_dir / "project.v").write_text("module project(input clk); endmodule\n")
    return project_dir


def _records(args, capsys, plain_records):
    capsys.readouterr()
    rc = cli_main.run([*args, "--plain"])
    output = capsys.readouterr()
    assert "Traceback" not in output.out + output.err
    return rc, plain_records(output.out)


def test_project_baseline_reports_a_missing_project_directory(tmp_path, capsys, plain_records):
    rc, records = _records(
        ["project", "baseline", "w", "--project", str(tmp_path / "no_such_project")],
        capsys,
        plain_records,
    )

    assert rc == 1
    assert records[0]["error"] == "project_baseline_failed"
    assert "no_such_project" in records[0]["reason"]


class TestNameLongerThanTheFileSystemAllows:
    @pytest.mark.parametrize(
        "args",
        [["workspace", "create", LONG], ["run", "--workspace", LONG]],
        ids=["workspace create", "run"],
    )
    def test_the_name_is_refused_with_a_record(
        self, tmp_path, monkeypatch, capsys, plain_records, args
    ):
        project_dir = _new_project(tmp_path, monkeypatch)
        before = sorted(path.name for path in project_dir.iterdir())

        rc, records = _records([*args, "--project", str(project_dir)], capsys, plain_records)

        assert rc == 1
        assert records[0]["error"] == "invalid_workspace"
        assert records[0]["reason"].endswith(TOO_LONG)
        assert sorted(path.name for path in project_dir.iterdir()) == before

    def test_a_fork_refuses_the_target_name(self, tmp_path):
        from types import SimpleNamespace

        from chipcompiler.cli.command_handlers.workspace_fork import fork

        result = fork(
            SimpleNamespace(project_dir=str(tmp_path)),  # type: ignore[arg-type]
            source_id="w",
            source_dir=str(tmp_path / "w"),
            target_id=LONG,
            from_step="",
            to_step="",
        )

        assert result.exit_code == 1
        assert list(result.records) == [
            {
                "kind": "error",
                "error": "invalid_workspace",
                "workspace_id": LONG,
                "reason": TOO_LONG,
            }
        ]
        assert list(tmp_path.iterdir()) == []

    def test_sweep_create_refuses_the_name(self, tmp_path, monkeypatch):
        project_dir = _new_project(tmp_path, monkeypatch)

        result = CliRunner().invoke(
            app,
            [
                "sweep",
                "create",
                "--name",
                LONG,
                "--param",
                "cts.max_fanout=20,30",
                "--project",
                str(project_dir),
            ],
        )

        assert result.exit_code != 0
        assert not isinstance(result.exception, OSError)
        assert "invalid sweep name: 300 characters long" in result.output
        assert not (project_dir / "experiments").exists()

    def test_the_limit_counts_bytes(self):
        assert not invalid_workspace_name("n" * MAX_WORKSPACE_NAME_BYTES)
        assert invalid_workspace_name("n" * (MAX_WORKSPACE_NAME_BYTES + 1))
        assert invalid_workspace_name("é" * (MAX_WORKSPACE_NAME_BYTES // 2 + 1))
