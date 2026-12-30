import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from chipcompiler.cli import main as cli_main


@pytest.fixture
def report_mocks(monkeypatch):
    """Stub workspace resolution and both report builders."""
    workspace = SimpleNamespace(
        directory="/tmp/ws",
        name="gcd",
        design=SimpleNamespace(name="gcd"),
        flow=SimpleNamespace(data={}),
        config={},
    )
    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", lambda _path: workspace)

    from types import SimpleNamespace as NS

    qor_report = NS(
        workspace="/tmp/ws",
        design="gcd",
        overall_score=72.5,
        scalar_summary=NS(score=72.5, status="GREEN", profile="balanced", weights={}),
        feasibility=NS(status="PASS", verdict="PASS", closure_gap=None, gates=[]),
        dimension_scores=[
            NS(key="timing", value=80.0, state="PASS", features=[NS(), NS()]),
        ],
    )

    from chipcompiler.engine.signoff.report_checklist import (
        ChecklistItemView,
        ChecklistReport,
    )

    checklist_report = ChecklistReport(
        available=True,
        workspace="/tmp/ws",
        status="attention",
        generated_at="2026-01-01T00:00:00Z",
        items=[
            ChecklistItemView(
                id="q.drc",
                step="drc",
                category="quality",
                title="DRC clean",
                state="failed",
                policy="block",
                blocked=True,
                summary="drc_count=2",
            ),
            ChecklistItemView(
                id="a.gds",
                step="harden",
                category="artifact",
                title="Harden GDS",
                state="warning",
                policy="warn",
                blocked=False,
                summary="missing",
            ),
        ],
        summary={"passed": 1, "blocked": 1, "attention": 1, "unavailable": 0},
    )
    # ChecklistReport.summary is a field default; set explicitly
    checklist_report.summary = {"passed": 1, "blocked": 1, "attention": 1, "unavailable": 0}

    from chipcompiler.analysis.qor import report as qor_module
    from chipcompiler.engine.signoff import report_checklist as checklist_module

    monkeypatch.setattr(qor_module, "build_qor_report", lambda ws: qor_report)
    monkeypatch.setattr(qor_module, "generate_qor_report", lambda ws, report=None: "QOR BODY")
    json_writes = []
    monkeypatch.setattr(
        "chipcompiler.analysis.qor.write_qor_report",
        lambda ws, analysis=None: json_writes.append((ws, analysis)),
    )
    monkeypatch.setattr(checklist_module, "build_checklist_report", lambda ws: checklist_report)
    monkeypatch.setattr(
        checklist_module, "generate_checklist_report", lambda ws, report=None: "CHECKLIST BODY"
    )
    return SimpleNamespace(
        workspace=workspace,
        qor=qor_report,
        checklist=checklist_report,
        json_writes=json_writes,
    )


class TestReportQor:
    @pytest.mark.parametrize("existing", [False, True])
    def test_qor_json_inspects_without_rendering_or_writing(
        self, capsys, monkeypatch, create_cli_project, report_mocks, existing
    ):
        project_dir = create_cli_project()
        run = Path(project_dir) / "default"
        run.mkdir()
        report_mocks.workspace.directory = str(run)
        paths = (run / "signoff/gcd_qor_report.txt", run / "home/qor_report.json")
        if existing:
            for path in paths:
                path.parent.mkdir()
                path.write_bytes(b"previous report")

        def snapshot():
            return [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths if p.exists()]

        before = snapshot()
        monkeypatch.setattr(
            "chipcompiler.analysis.qor.report.generate_qor_report",
            lambda *args: pytest.fail("JSON inspection should not render text"),
        )
        payload = {"schema_version": 3, "feasibility": {"status": "PASS"}}
        report_mocks.qor.to_dict = lambda: payload

        rc = cli_main.run(["report", "qor", "--project", project_dir, "--json"])

        records = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert records[0]["qor"] == payload
        assert records[0]["report"] == "qor"
        assert records[0]["status"] == "ok"
        assert "path" not in records[0]
        assert report_mocks.json_writes == []
        assert snapshot() == before
        assert (run / "signoff").exists() == existing

    def test_qor_json_writes_only_explicit_destination(
        self, tmp_path, capsys, create_cli_project, report_mocks
    ):
        project_dir = create_cli_project()
        run = Path(project_dir) / "default"
        run.mkdir()
        report_mocks.workspace.directory = str(run)
        report_mocks.qor.to_dict = lambda: {"design": "gcd"}
        path = tmp_path / "explicit.txt"
        args = ["report", "qor", "--project", project_dir, "--json", "-o", str(path)]
        assert cli_main.run(args) == 0
        record = json.loads(capsys.readouterr().out)[0]
        assert record["status"] == "written"
        assert record["path"] == str(path)
        assert record["qor"] == {"design": "gcd"}
        assert path.read_text() == "QOR BODY"
        assert not (run / "signoff").exists()
        assert report_mocks.json_writes == []

    def test_qor_writes_default_destination(
        self, tmp_path, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        report_mocks.workspace.directory = run_dir

        rc = cli_main.run(["report", "qor", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["report"] == "qor"
        assert record["status"] == "written"
        assert record["overall_score"] == "72.5"
        assert json.loads(record["dimensions"])[0]["dimension"] == "timing"
        expected = os.path.join(run_dir, "signoff", "gcd_qor_report.txt")
        assert record["path"] == expected
        with open(expected) as f:
            assert f.read() == "QOR BODY"

    def test_qor_refreshes_workspace_json_from_same_snapshot(
        self, capsys, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        report_mocks.workspace.directory = run_dir

        rc = cli_main.run(["report", "qor", "--project", project_dir, "--plain"])

        assert rc == 0
        assert report_mocks.json_writes == [(report_mocks.workspace, report_mocks.qor)]

    def test_qor_json_refresh_failure_only_warns(
        self, monkeypatch, capsys, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        report_mocks.workspace.directory = run_dir

        def boom(ws, analysis=None):
            raise OSError("disk full")

        monkeypatch.setattr("chipcompiler.analysis.qor.write_qor_report", boom)

        rc = cli_main.run(["report", "qor", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert records[0]["status"] == "written"
        assert records[1]["warning"] == "qor_json_refresh_failed"
        assert "disk full" in records[1]["reason"]
        assert os.path.isfile(os.path.join(run_dir, "signoff", "gcd_qor_report.txt"))

    def test_qor_write_failure_is_a_structured_error_not_a_traceback(
        self, tmp_path, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        report_mocks.workspace.directory = run_dir
        # An existing report must survive a failed write, and the failure
        # must surface as a structured record, never a traceback.
        existing = os.path.join(run_dir, "signoff", "gcd_qor_report.txt")
        os.makedirs(os.path.dirname(existing))
        with open(existing, "w") as f:
            f.write("PREVIOUS REPORT")

        real_replace = os.replace

        def failing_replace(src, dst):
            if str(dst).endswith("gcd_qor_report.txt"):
                raise OSError(28, "No space left on device")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", failing_replace)

        rc = cli_main.run(["report", "qor", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "report_write_failed"
        assert "No space left" in record["reason"]
        with open(existing) as f:
            assert f.read() == "PREVIOUS REPORT"

    def test_qor_output_override(
        self, tmp_path, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        override = str(tmp_path / "qor.txt")

        rc = cli_main.run(["report", "qor", "-o", override, "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["path"] == override
        assert os.path.isfile(override)
        assert report_mocks.json_writes == []

    def test_qor_with_workspace_flag(self, tmp_path, capsys, monkeypatch, report_mocks):
        os.makedirs(tmp_path / "ws")
        rc = cli_main.run(
            ["report", "qor", "--project", str(tmp_path), "--workspace", "ws", "--plain"]
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "report=qor" in out
        assert os.path.isfile(os.path.join(str(tmp_path / "ws"), "signoff", "gcd_qor_report.txt"))


class TestReportChecklist:
    def test_checklist_records_summary(
        self, tmp_path, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        report_mocks.workspace.directory = run_dir

        rc = cli_main.run(["report", "checklist", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["report"] == "checklist"
        assert record["status"] == "written"
        assert record["checklist_status"] == "attention"
        assert record["blocked"] == "1"
        assert record["attention"] == "1"
        assert record["items"] == "2"
        expected = os.path.join(run_dir, "signoff", "checklist_report.txt")
        assert record["path"] == expected
        with open(expected) as f:
            assert f.read() == "CHECKLIST BODY"

    def test_checklist_unavailable_maps_to_error(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        from types import SimpleNamespace as NS

        monkeypatch.setattr(
            "chipcompiler.storage.workspace.load_workspace",
            lambda _path: NS(
                directory="/tmp/x", name="g", flow=NS(data={}), design=NS(name="g"), config={}
            ),
        )
        from chipcompiler.engine.signoff import report_checklist as checklist_module

        monkeypatch.setattr(
            checklist_module,
            "build_checklist_report",
            lambda ws: checklist_module.ChecklistReport(available=False, workspace="/tmp/x"),
        )
        monkeypatch.setattr(
            checklist_module, "generate_checklist_report", lambda ws, report=None: "UNAVAILABLE"
        )

        rc = cli_main.run(["report", "checklist", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "checklist_unavailable"


class TestReportSummary:
    def test_summary_writes_default_destination(
        self, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        report_mocks.workspace.directory = run_dir
        calls = []

        def generate_summary(workspace):
            calls.append(workspace)
            return "LINE1\nLINE2"

        monkeypatch.setattr("chipcompiler.engine.signoff.generate_text_report", generate_summary)

        rc = cli_main.run(["report", "summary", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["report"] == "summary"
        assert record["status"] == "written"
        assert record["design"] == "gcd"
        assert record["bytes"] == str(len(b"LINE1\nLINE2"))
        expected_path = os.path.join(run_dir, "signoff", "gcd_design_summary.txt")
        assert record["path"] == expected_path
        with open(expected_path) as f:
            assert f.read() == "LINE1\nLINE2"
        assert calls == [report_mocks.workspace]

    def test_summary_output_override(
        self, tmp_path, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        monkeypatch.setattr(
            "chipcompiler.engine.signoff.generate_text_report", lambda _workspace: "REPORT BODY"
        )
        override = str(tmp_path / "custom.txt")

        rc = cli_main.run(
            ["report", "summary", "-o", override, "--project", project_dir, "--plain"]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 0
        assert record["path"] == override
        assert os.path.isfile(override)

    def test_summary_failure_maps_to_error(
        self, capsys, monkeypatch, create_cli_project, report_mocks, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))

        def fail(_workspace):
            raise RuntimeError("boom")

        monkeypatch.setattr("chipcompiler.engine.signoff.generate_text_report", fail)

        rc = cli_main.run(["report", "summary", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "report_failed"


class TestReportWorkspaceResolution:
    def test_unresolved_workspace_rejected_before_load(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        monkeypatch.setattr(
            "chipcompiler.storage.workspace.load_workspace",
            lambda _path: pytest.fail("missing workspaces must be rejected before workspace load"),
        )

        rc = cli_main.run(
            ["report", "qor", "--project", str(tmp_path), "--workspace", "absent", "--plain"]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_workspace"
        assert record["workspace"] == str(tmp_path / "absent")

    def test_missing_run_workspace(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()  # no runs/default

        rc = cli_main.run(["report", "qor", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_workspace"
