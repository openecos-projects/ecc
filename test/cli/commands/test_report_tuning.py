"""The project tuning entry and its compatibility alias must stay interchangeable."""

import json

import pytest

from chipcompiler.cli import main


@pytest.fixture
def project(tmp_path, create_flow_json):
    workspaces = [{"workspace_id": name} for name in ("trial", "baseline")]
    (tmp_path / "project.json").write_text(
        json.dumps({"schema_version": 1, "workspaces": workspaces})
    )
    for workspace in workspaces:
        create_flow_json(tmp_path / workspace["workspace_id"], profile="pretty")
    return tmp_path


def test_tuning_alias_preserves_report_contract_and_files(project, capsys):
    def contents():
        return {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}

    before = contents()
    args = [
        "--project",
        str(project),
        "--workspace",
        "trial",
        "--compare",
        "baseline",
        "--objective",
        "active_std_cell_area",
        "--constraint",
        '{"metric":"sta_hold_wns","operator":">=","value":0,"unit":"ns"}',
        "--set",
        "timing_opt.hold_margin=0.1",
        "--json",
    ]
    outputs = []
    for name in ("tuning", "quality"):
        assert main.run(["report", name, *args]) == 0
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1]
    (record,) = json.loads(outputs[0])
    assert set(record) == {"report", "quality"} and record["report"] == "quality"
    assert record["quality"]["workspaceId"] == "trial"
    assert record["quality"]["comparison"]["baselineId"] == "baseline"
    tuning = record["quality"]["tuning"]
    assert tuning["ruleVersion"] == "ecc.tuning/1"
    assert tuning["action"] == "review_evidence" and tuning["selection"] is None
    assert record["quality"]["comparison"]["experiments"] == []
    assert contents() == before


@pytest.mark.parametrize("flags", [[], ["--plain"], ["--history-limit", "0", "--json"]])
def test_text_and_error_parity_from_workspace(project, monkeypatch, capsys, flags):
    monkeypatch.chdir(project / "trial")

    def invoke(name):
        status = main.run(["report", name, *flags])
        return status, capsys.readouterr()

    status, output = invoke("tuning")
    assert (status, output) == invoke("quality")
    if "--json" in flags:
        assert status == 1 and json.loads(output.out)[0]["error"] == "QUALITY_INVALID"
    else:
        assert status == 0 and "trial" in output.out


def test_tuning_help_points_to_offline_guide(capsys):
    assert main.run(["report", "--help"]) == 0
    assert "tuning" in capsys.readouterr().out
    for name in ("tuning", "quality"):
        assert main.run(["report", name, "--help"]) == 0
        output = capsys.readouterr().out
        assert "ecc doc tuning" in output and "--objective" in output


@pytest.mark.parametrize("group", ["report", "doc"])
def test_tuning_is_discoverable_through_shell_completion(monkeypatch, capsys, group):
    monkeypatch.setenv("_ECC_COMPLETE", "complete_bash")
    monkeypatch.setenv("COMP_WORDS", f"ecc {group} t")
    monkeypatch.setenv("COMP_CWORD", "2")

    assert main.run([]) == 0
    assert "tuning" in capsys.readouterr().out.splitlines()
