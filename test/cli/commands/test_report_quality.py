"""The public command must work against a read-only checkout with no local PDK."""

import json
from pathlib import Path

import pytest

from chipcompiler.analysis.qor.metrics_contract import QOR_METRICS_SCHEMA_VERSION
from chipcompiler.cli import main
from chipcompiler.data.artifacts.names import QOR_METRICS_PATH


@pytest.fixture
def example_project(tmp_path: Path) -> Path:
    project = tmp_path / "counter"
    workspace = project / "baseline"
    home = workspace / "home"
    folder = workspace / "01_synthesis"
    home.mkdir(parents=True)
    folder.mkdir()
    manifest = {
        "schema_version": 1,
        "workspaces": [
            {
                "workspace_id": "baseline",
                "workspace_path": "baseline",
                "start_step": "synthesis",
                "end_step": "synthesis",
            }
        ],
    }
    (project / "project.json").write_text(json.dumps(manifest))
    step = {
        "name": "synthesis",
        "state": "Success",
        "tool": "example",
        "runtime": "0:00:12",
        "directory": folder.name,
    }
    flow = {"steps": [step], "schema_version": 1}
    (home / "flow.json").write_text(json.dumps(flow))
    (folder / "state.json").write_text(json.dumps({"step": "synthesis", **step}))
    (home / "engineering-snapshot.json").write_text(
        json.dumps(
            {
                "schemaVersion": 7,
                "workspaceId": "baseline",
                "workspaceRevision": 12,
                "flow": flow,
            }
        )
    )
    return project


def _read(project: Path, capsys, *opts):
    status = main.run(["report", "quality", "--project", str(project), "--json", *opts])
    output = capsys.readouterr()
    return status, json.loads(output.out)[0]


def test_cli_is_read_only_with_an_invalid_parameter_preview(example_project, capsys, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Quality review must never run EDA, recover an import or build a new snapshot.")

    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", forbidden)
    monkeypatch.setattr("chipcompiler.engine.snapshot.store.create_engineering_snapshot", forbidden)
    monkeypatch.setattr("chipcompiler.engine.flow.runner.EngineFlow.run_steps", forbidden)
    monkeypatch.setattr(
        "chipcompiler.project.records.import_journal.run_project_read_consistent", forbidden
    )

    def contents():
        return {p: p.read_bytes() for p in example_project.rglob("*") if p.is_file()}

    before = contents()
    result, record = _read(
        example_project,
        capsys,
        "--workspace",
        "baseline",
        "--expected-revision",
        "12",
        "--set",
        "unknown.knob=4",
        "--objective",
        "die_area",
    )
    assert result == 0 and record["report"] == "quality"
    report = record["quality"]
    assert report["workspaceId"] == "baseline" and report["workspaceRevision"] == 12
    assert report["history"]["steps"][0]["currentSeconds"] == 12
    assert report["parameters"]["preview"]["valid"] is False
    assert report["comparison"]["objectives"] == ["die_area"]
    assert report["tuning"]["selection"] is None
    assert report["tuning"]["ruleVersion"] == "ecc.tuning/1"
    assert contents() == before


def test_text_output_infers_managed_workspace(example_project, capsys, monkeypatch):
    monkeypatch.chdir(example_project / "baseline")
    assert main.run(["report", "quality", "--plain"]) == 0
    text = capsys.readouterr().out
    assert text.count("Next  ") == 1 and "Next  review_evidence" in text
    assert "baseline @ 12" in text and "synthesis" in text and "12.00" in text
    assert not (example_project / "analysis").exists()


def test_single_run_text_shows_measured_zero_and_missing_objective(example_project, capsys):
    path = example_project / "baseline" / "01_synthesis" / QOR_METRICS_PATH
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "schema_version": QOR_METRICS_SCHEMA_VERSION,
                "status": "success",
                "step": "synthesis",
                "tool": "example",
                "metrics": [
                    {"id": "synthesis_cell_area", "value": 14.2, "unit": "um^2"},
                    {"id": "synthesis_wire_count", "value": 0, "unit": "count"},
                ],
            }
        )
    )
    args = [
        "report",
        "quality",
        "--plain",
        "--project",
        str(example_project),
        "--objective",
        "die_area",
        "--constraint",
        '{"metric":"synthesis_wire_count","operator":"<=","value":2,"unit":"count"}',
    ]
    assert main.run(args) == 0
    rows = capsys.readouterr().out.splitlines()
    assert [row.split() for row in rows if row.startswith("Measured")] == [
        ["Measured", "die_area", "-", "um^2"],
        ["Measured", "synthesis_wire_count", "0", "count"],
        ["Measured", "synthesis_cell_area", "14.2", "um^2"],
    ]
    current = next(row for row in rows if row.startswith("synthesis "))
    assert current.split()[1:3] == ["12.00", "-"]


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["--expected-revision", "10"], "QUALITY_STALE"),
        (["--workspace", "../outside"], "QUALITY_INVALID"),
        (["--compare", "baseline"], "QUALITY_INVALID"),
        (["--set", "p=1", "--set", "p=2"], "QUALITY_INVALID"),
        (["--set", "p=/untrusted"], "QUALITY_INVALID"),
        (["--set", "mode=../untrusted"], "QUALITY_INVALID"),
        (["--history-limit", "0"], "QUALITY_INVALID"),
        (["--history-limit", "65"], "QUALITY_INVALID"),
        (["--objective", "unknown"], "QUALITY_INVALID"),
        (["--constraint", "not-json"], "QUALITY_INVALID"),
        (
            ["--constraint", '{"metric":"die_area","operator":"<=","value":1,"unit":"ns"}'],
            "QUALITY_INVALID",
        ),
        (["--constraint", "[]"], "QUALITY_INVALID"),
        (["--refresh-index", "--clear-index"], "QUALITY_INVALID"),
    ],
)
def test_command_errors_are_bounded_and_never_publish(example_project, capsys, argv, code):
    status, error = _read(example_project, capsys, *argv)
    assert status != 0 and error["error"] == code
    assert str(example_project) not in json.dumps(error)
    assert not (example_project / "analysis").exists()


def test_explicit_project_index_lifecycle(example_project, capsys):
    for flag, expected in (("--refresh-index", "current"), ("--clear-index", "absent")):
        status, result = _read(example_project, capsys, flag)
        assert status == 0 and result["quality"]["history"]["index"]["status"] == expected
    assert not list((example_project / "analysis").iterdir())
