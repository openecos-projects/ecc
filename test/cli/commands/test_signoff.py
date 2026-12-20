import io
import os
import sys
import tarfile
from types import SimpleNamespace

import pytest

from chipcompiler.cli import main as cli_main


@pytest.fixture
def workspace_stub(monkeypatch):
    """Patch workspace resolution and engine/runtime calls for signoff tests."""
    seen = SimpleNamespace(
        load_path=None,
        inspect=None,
        export=None,
    )
    workspace = SimpleNamespace(
        directory="/tmp/ws",
        name="gcd",
        design=SimpleNamespace(name="gcd"),
        flow=SimpleNamespace(data={}),
        config={},
    )

    def fake_load_workspace(path):
        seen.load_path = path
        return workspace

    monkeypatch.setattr("chipcompiler.storage.workspace.load_workspace", fake_load_workspace)
    return SimpleNamespace(seen=seen, workspace=workspace)


REVIEW = {
    "status": "attention",
    "groups": [
        {
            "id": "harden",
            "label": "harden",
            "status": "ready",
            "available": 4,
            "expected": 4,
            "summary": {},
        },
        {
            "id": "sta",
            "label": "STA",
            "status": "attention",
            "available": 2,
            "expected": 3,
            "summary": {},
        },
    ],
    "risks": [
        {
            "severity": "warning",
            "title": "STA report missing",
            "summary": "one corner lacks reports",
            "details": [{"location": "sta_ecc/report/MAX_125", "reason": "file missing"}],
        },
    ],
}


def _patch_inspect(monkeypatch, review=REVIEW):
    monkeypatch.setattr(
        "chipcompiler.engine.signoff.export.inspect_signoff_package",
        lambda workspace: review,
    )


def _patch_export(monkeypatch, destination="/tmp/pkg.tar.gz", error=None):
    calls = []

    def fake_export(workspace, output_path, additional_files=None, *, include_debug=False):
        calls.append(
            {
                "workspace": workspace,
                "output_path": output_path,
                "additional_files": additional_files,
                "include_debug": include_debug,
            }
        )
        if error is not None:
            raise error
        return destination

    monkeypatch.setattr(
        "chipcompiler.engine.signoff.export.export_signoff_package_archive", fake_export
    )
    return calls


class TestSignoffInspect:
    def test_inspect_payload(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub, plain_records
    ):
        project_dir = create_cli_project()
        run_dir = os.path.join(project_dir, "default")
        os.makedirs(run_dir)
        _patch_inspect(monkeypatch)

        rc = cli_main.run(["signoff", "inspect", "--project", project_dir, "--plain"])

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        summary = records[0]
        assert summary["signoff"] == "inspect"
        assert summary["status"] == "attention"
        groups = [r for r in records if "group" in r]
        assert [g["group"] for g in groups] == ["harden", "sta"]
        risks = [r for r in records if "risk" in r]
        assert risks[0]["title"] == "STA report missing"

    def test_inspect_blocked_still_exits_zero(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        _patch_inspect(monkeypatch, {"status": "blocked", "groups": [], "risks": []})

        rc = cli_main.run(["signoff", "inspect", "--project", project_dir, "--plain"])

        assert rc == 0
        assert plain_records(capsys.readouterr().out)[0]["status"] == "blocked"

    def test_inspect_text_rendering(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        _patch_inspect(monkeypatch)

        rc = cli_main.run(["signoff", "inspect", "--project", project_dir])

        out = capsys.readouterr().out
        assert rc == 0
        assert "[signoff]" in out
        assert "harden" in out
        assert "STA report missing" in out

    def test_inspect_with_workspace_flag(self, tmp_path, capsys, monkeypatch, workspace_stub):
        _patch_inspect(monkeypatch)
        os.makedirs(tmp_path / "ws")

        rc = cli_main.run(
            ["signoff", "inspect", "--project", str(tmp_path), "--workspace", "ws", "--plain"]
        )

        assert rc == 0
        assert workspace_stub.seen.load_path == str(tmp_path / "ws")

    def test_unresolved_workspace_rejected_before_load(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        monkeypatch.setattr(
            "chipcompiler.storage.workspace.load_workspace",
            lambda _path: pytest.fail("missing workspaces must be rejected before workspace load"),
        )

        rc = cli_main.run(
            ["signoff", "inspect", "--project", str(tmp_path), "--workspace", "absent", "--plain"]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_workspace"
        assert record["workspace"] == str(tmp_path / "absent")

    def test_missing_run_workspace(
        self, tmp_path, capsys, monkeypatch, create_cli_project, plain_records
    ):
        project_dir = create_cli_project()  # no runs/default directory

        rc = cli_main.run(["signoff", "inspect", "--project", project_dir, "--plain"])

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "missing_workspace"


class TestSignoffExport:
    def test_export_records_path(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        calls = _patch_export(monkeypatch, destination="/tmp/out/pkg.tar.gz")

        rc = cli_main.run(
            ["signoff", "export", "-o", "/tmp/out/pkg.tar.gz", "--project", project_dir, "--plain"]
        )

        records = plain_records(capsys.readouterr().out)
        assert rc == 0
        assert records[0] == {
            "signoff": "export",
            "status": "exported",
            "path": "/tmp/out/pkg.tar.gz",
            "inspect_cmd": f"ecc signoff inspect --project {project_dir} --workspace default",
        }
        assert calls[0]["output_path"] == "/tmp/out/pkg.tar.gz"
        assert calls[0]["include_debug"] is False

    def test_export_forwards_include_debug(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        calls = _patch_export(monkeypatch)

        rc = cli_main.run(
            [
                "signoff",
                "export",
                "-o",
                "/tmp/pkg.tar.gz",
                "--include-debug",
                "--project",
                project_dir,
            ]
        )

        assert rc == 0
        assert calls[0]["include_debug"] is True

    def test_export_reads_additional_files_from_stdin_tar(
        self, tmp_path, monkeypatch, create_cli_project, workspace_stub
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        calls = _patch_export(monkeypatch)
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            content = b"summary\n"
            member = tarfile.TarInfo("reports/design.md")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload.getvalue())))

        rc = cli_main.run(
            [
                "signoff",
                "export",
                "-o",
                "/tmp/pkg.tar.gz",
                "--additional-files",
                "-",
                "--project",
                project_dir,
            ]
        )

        assert rc == 0
        assert calls[0]["additional_files"] == [
            {"archivePath": "reports/design.md", "content": "summary\n"}
        ]

    def test_export_rejects_link_in_additional_tar(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub, plain_records
    ):
        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        calls = _patch_export(monkeypatch)
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            member = tarfile.TarInfo("reports/link")
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
            archive.addfile(member)
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload.getvalue())))

        rc = cli_main.run(
            [
                "signoff",
                "export",
                "-o",
                "/tmp/pkg.tar.gz",
                "--additional-files",
                "-",
                "--project",
                project_dir,
                "--plain",
            ]
        )

        assert rc == 1
        assert plain_records(capsys.readouterr().out)[0]["error"] == "invalid_additional_files"
        assert calls == []

    def test_export_reports_additional_file_on_a_packaged_path(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub, plain_records
    ):
        from chipcompiler.engine.signoff.export import SignoffAdditionalFileError

        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        _patch_export(
            monkeypatch,
            error=SignoffAdditionalFileError(
                "additional file path is already used by the signoff package: harden/gcd.gds"
            ),
        )

        rc = cli_main.run(
            ["signoff", "export", "-o", "/tmp/pkg.tar.gz", "--project", project_dir, "--plain"]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "invalid_additional_files"
        assert "harden/gcd.gds" in record["reason"]

    def test_export_incomplete_maps_to_error(
        self, tmp_path, capsys, monkeypatch, create_cli_project, workspace_stub, plain_records
    ):
        from chipcompiler.engine.signoff.export import SignoffExportError

        project_dir = create_cli_project()
        os.makedirs(os.path.join(project_dir, "default"))
        _patch_export(
            monkeypatch,
            error=SignoffExportError("signoff package is incomplete: x"),
        )

        rc = cli_main.run(
            ["signoff", "export", "-o", "/tmp/pkg.tar.gz", "--project", project_dir, "--plain"]
        )

        record = plain_records(capsys.readouterr().out)[0]
        assert rc == 1
        assert record["error"] == "signoff_incomplete"
        assert "incomplete" in record["reason"]
