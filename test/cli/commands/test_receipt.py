import json
import shlex
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chipcompiler.cli.app import app
from chipcompiler.cli.core.types import CommandResult
from chipcompiler.cli.core.version_info import ecc_version


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def experiment(tmp_path):
    workspace = tmp_path / "run01"
    home = workspace / "home"
    _write(
        tmp_path / "project.json",
        {
            "name": "lab",
            "root_path": "/home/private",
            "token": "DO_NOT_PUBLISH",
            "workspaces": [{"workspace_id": "baseline", "workspace_path": str(workspace)}],
        },
    )
    (tmp_path / "ecc.toml").write_text(
        '[flow]\npreset="rtl2gds"\nskip_steps=["drc"]\n'
        '[design]\nname="counter"\ntop="old"\nrtl=["/Users/private/rtl.v"]\n'
        '[pdk]\nname="ics55"\nversion="v2"\nroot="/home/private/pdk"\n'
    )
    _write(
        home / "flow.json",
        {
            "steps": [
                {
                    "name": "synthesis",
                    "state": "Success",
                    "tool": "yosys",
                    "directory": "01_synthesis_yosys",
                },
                {"name": "sta", "state": "Success", "tool": "ecc", "directory": "09_sta_ecc"},
                {"name": "drc", "state": "Success", "tool": "ecc", "directory": "10_drc_ecc"},
                {"name": "lvs", "state": "Skipped", "tool": "ecc", "directory": "11_lvs_ecc"},
                {"name": "emir", "state": "Incomplete", "tool": "ecc", "directory": "12_emir_ecc"},
            ]
        },
    )
    (home / "params.toml").write_text(
        '[design]\ntop="counter_top"\nfrequency_mhz=250\n'
        '[flow]\nskip_steps=["antenna_check"]\n'
        '[params]\napi_key="DO_NOT_PUBLISH"\n'
        "[params.core]\nutilitization=0.70\n"
        '[params.step_params.placement]\n"place.target_density"=0.65\n'
    )
    (workspace / "origin").mkdir()
    (workspace / "origin/private.v").write_text("module DO_NOT_PUBLISH; endmodule")
    _write(
        home / "checklist.json",
        {
            "status": "attention",
            "checklist": [
                {
                    "id": "quality.emir.technology",
                    "step": "emir",
                    "state": "warning",
                    "summary": "placeholder /home/private DO_NOT_PUBLISH",
                },
                {"id": "quality.sta.drv_clean", "policy": "warn", "state": "failed"},
                {"id": "formal", "state": "skipped"},
            ],
        },
    )
    _write(home / "qor_summary.json", {"score": 74.1, "core_area": 100, "secret": "DO_NOT_PUBLISH"})
    _write(
        workspace / "09_sta_ecc/analysis/qor_summary.json",
        {
            "schema_version": 4,
            "step": "sta",
            "quality_status": "blocked",
            "gates": [{"metrics": [{"id": "sta_setup_wns", "actual": -0.03}]}],
        },
    )
    for step, key in (("10_drc_ecc", "drc_count"), ("11_lvs_ecc", "lvs_count")):
        _write(
            workspace / step / "analysis/qor_metrics.json",
            {
                "schema_version": 3,
                "metrics": [{"id": key, "value": 0}],
            },
        )
    return workspace


def _receipt(workspace, *args):
    result = CliRunner().invoke(
        app, ["receipt", "--workspace", str(workspace), *args], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    return result.stdout


def test_json_receipt_is_portable_and_read_only(experiment, monkeypatch):
    def snapshot():
        return {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in experiment.parent.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(experiment.parent))
    text = _receipt(experiment, "--format", "json")
    assert all(
        secret not in text
        for secret in (
            str(experiment),
            "/home/",
            "/Users/",
            "DO_NOT_PUBLISH",
            "api_key",
            "private.v",
        )
    )
    receipt = json.loads(text)
    assert receipt["schemaVersion"] == "ecc-experiment-receipt-v1"
    digest = receipt["design"]["sourceDigest"]
    assert digest.startswith("sha256:") and len(digest) == 71
    assert receipt["design"] == {
        "project": "lab",
        "name": "counter",
        "top": "counter_top",
        "sourceDigest": digest,
        "gitCommit": None,
    }
    assert receipt["toolchain"] == {
        "eccVersion": ecc_version(),
        "eccVersionSource": "receipt runtime",
        "pdkId": "ics55",
        "pdkVersion": "v2",
        "profile": "rtl2gds",
    }
    assert receipt["execution"] == {
        "completedSteps": 3,
        "totalSteps": 5,
        "skip_steps": ["antenna_check"],
    }
    assert receipt["parameters"] == {
        "floorplan.core_util": 0.7,
        "clock_period": 4,
        "frequency_mhz": 250,
        "place.target_density": 0.65,
    }
    assert receipt["qor"] == {
        "score": 74.1,
        "qualityByStep": {"sta": "blocked"},
        "sta_setup_wns": -0.03,
        "sta_setup_tns": None,
        "sta_hold_wns": None,
        "sta_hold_tns": None,
        "drc_count": 0,
        "lvs_count": None,
        "synthesis_cell_area": None,
        "core_area": 100,
        "std_cell_area": None,
        "die_area": None,
    }
    scope = receipt["evidenceScope"]
    assert scope["attentionItems"] == ["quality.emir.technology", "quality.sta.drv_clean"]
    assert scope["skippedChecks"] == ["antenna_check", "formal", "lvs"]
    assert "Synthetic EMIR" in scope["emir"]
    assert "NOT a foundry signoff approval" in scope["signoff"]
    assert (
        receipt["reproduceCommand"]
        == "ecc run --project . --workspace baseline --from synthesis --to emir"
    )
    assert snapshot() == before


def test_markdown_and_output(experiment):
    text = _receipt(experiment)
    assert all(
        part in text
        for part in (
            "# ECC Experiment Receipt",
            "3/5",
            "skip_steps",
            "Synthetic EMIR",
            "quality.sta.drv_clean",
            "antenna_check",
            "NOT a foundry signoff",
            "floorplan.core_util",
            "sta_setup_wns",
            "-0.03",
            "```sh\necc run --project .",
        )
    )
    assert "DO_NOT_PUBLISH" not in text and "/home/" not in text
    output = experiment.parent / "receipt.md"
    assert _receipt(experiment, "--format", "markdown", "--output", str(output)) == ""
    assert output.read_text() == text


def test_missing_reports_and_git_probe(tmp_path, monkeypatch):
    workspace = tmp_path / "partial"
    _write(workspace / "home/flow.json", {"steps": [{"name": "sta", "state": "Unstart"}]})
    _write(
        workspace / "config/emir_ecc.json",
        {"technology_file_path": "/home/private/ics55_synthetic.tech"},
    )

    def git(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=b"a" * 40 + b"\n")

    monkeypatch.setattr(subprocess, "run", git)
    value = json.loads(_receipt(workspace, "--format", "json"))
    assert value["design"]["gitCommit"] == "a" * 40
    assert value["design"]["sourceDigest"] is None
    assert value["qor"]["score"] is None
    assert value["evidenceScope"]["checklistStatus"] == "unavailable"
    assert "Synthetic EMIR" in value["evidenceScope"]["emir"]
    assert "unavailable" in _receipt(workspace)


def test_invalid_ledger_and_metadata_overwrite_are_rejected(tmp_path):
    path = tmp_path / "home/flow.json"
    for data in ({}, {"steps": [{"name": "sta", "state": "Success"}]}):
        _write(path, data)
        args = ["receipt", "--workspace", str(tmp_path)]
        if data:
            args += ["--output", str(path)]
        result = CliRunner().invoke(app, args)
        assert result.exit_code != 0
        assert json.loads(path.read_text()) == data


def test_receipt_excludes_credentials_in_public_fields(experiment):
    with (experiment / "home/params.toml").open("a") as stream:
        stream.write('[pdk]\nprofile = "ecc_pat_123456789"\nversion = "/home/private/v2"\n')
    for output in ("json", "markdown"):
        text = _receipt(experiment, "--format", output)
        assert "ecc_pat_" not in text and "private" not in text


def test_receipt_command_reaches_run_with_recorded_range(experiment, monkeypatch):
    command = json.loads(_receipt(experiment, "--format", "json"))["reproduceCommand"]
    seen = []

    def inspect_run(request, context):
        seen.append((request.workspace, request.from_step, request.to_step, request.param_set))
        return CommandResult.ok([{"status": "ok"}])

    monkeypatch.chdir(experiment.parent)
    monkeypatch.setattr("chipcompiler.cli.command_handlers.project.run", inspect_run)
    result = CliRunner().invoke(app, shlex.split(command)[1:], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert seen == [("baseline", "synthesis", "emir", ())]
