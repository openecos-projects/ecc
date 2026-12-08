"""What a reproducible package records and how its report rates it (#596)."""

import hashlib
import json

import pytest
from typer.testing import CliRunner

from chipcompiler.cli.app import app
from chipcompiler.cli.experiments import operations

RTL = "module top(input clk); endmodule\n"


def _workspace(project, *, flow, checklist=None, qor=None, rtl=RTL):
    workspace = project / "w"
    (workspace / "home").mkdir(parents=True)
    (project / "ecc.toml").write_text('[design]\nname = "top"\n')
    manifest = {
        "schema_version": 1,
        "design_name": "top",
        "root_path": str(project),
        "workspaces": [{"workspace_id": "w", "workspace_path": str(workspace)}],
    }
    (project / "project.json").write_text(json.dumps(manifest))
    (workspace / "home" / "flow.json").write_text(json.dumps(flow))
    if checklist is not None:
        (workspace / "home" / "checklist.json").write_text(json.dumps(checklist))
    if qor is not None:
        (workspace / "home" / "qor_report.json").write_text(json.dumps(qor))
    if rtl is not None:
        (workspace / "origin" / "pre_CTS").mkdir(parents=True)
        (workspace / "origin" / "top.v").write_text(rtl)
        (workspace / "origin" / "pre_CTS" / "TYP.tcl").write_text("create_clock clk\n")
    return workspace


def _package(tmp_path, **evidence):
    project = tmp_path / "project"
    workspace = _workspace(project, **evidence)
    package = tmp_path / "evidence.tar.gz"
    operations.export_package(project, workspace, package)
    return package


# The shapes the current tools write: step `state`, checklist `checklist` items
# with `state`, and the QoR score under `scalar_summary`.
CURRENT_FLOW = {
    "schema_version": 3,
    "steps": [
        {"name": "synthesis", "tool": "yosys", "state": "Success"},
        {"name": "sta", "tool": "ecc", "state": "Success"},
    ],
}
CURRENT_CHECKLIST = {
    "schema_version": 3,
    "status": "ready",
    "checklist": [
        {"id": "artifact.synthesis.netlist", "policy": "block", "state": "pass", "blocked": False},
        {"id": "quality.sta.setup", "policy": "block", "state": "pass", "blocked": False},
    ],
}
CURRENT_QOR = {"scalar_summary": {"score": 99.75, "status": "GREEN"}}


def test_the_report_rates_a_completed_workspace(tmp_path):
    package = _package(tmp_path, flow=CURRENT_FLOW, checklist=CURRENT_CHECKLIST, qor=CURRENT_QOR)

    summary = operations.package_report(package)["summary"]

    assert summary["flow_status"] == "success"
    assert summary["checklist_status"] == "passed"
    assert summary["qor"] == 99.75
    assert summary["reasons"]["flow"] == summary["reasons"]["qor"] == "ok"


def test_the_report_rates_a_package_like_diagnose_rates_the_workspace(tmp_path):
    checklist = {
        "checklist": [
            {"id": "a", "policy": "block", "state": "pass", "blocked": False},
            {"id": "b", "policy": "block", "state": "failed", "blocked": True},
        ]
    }
    flow = {
        "steps": [{"name": "synthesis", "state": "Success"}, {"name": "sta", "state": "Unstart"}]
    }
    package = _package(tmp_path, flow=flow, checklist=checklist, qor=CURRENT_QOR)

    summary = operations.package_report(package)["summary"]
    diagnosis = operations.diagnose_workspace(tmp_path / "project", "w")

    assert summary["flow_status"] == diagnosis["flow"]["status"] != "unknown"
    assert summary["checklist_status"] == diagnosis["checklist"]["status"] == "blocked"
    assert summary["qor"] == diagnosis["qor"]["score"]


def test_an_unrated_qor_report_stays_unknown(tmp_path):
    package = _package(
        tmp_path,
        flow=CURRENT_FLOW,
        checklist=CURRENT_CHECKLIST,
        qor={"scalar_summary": {"score": None, "status": "NOT_RATED"}},
    )

    summary = operations.package_report(package)["summary"]

    assert summary["qor"] == "unknown"
    assert summary["reasons"]["qor"] == "ok"


def test_the_older_evidence_shapes_are_still_read(tmp_path):
    package = _package(
        tmp_path,
        flow={"status": "success"},
        checklist={"items": [{"status": "passed"}, {"status": "warning"}]},
        qor={"score": 91},
    )

    summary = operations.package_report(package)["summary"]

    assert (summary["flow_status"], summary["checklist_status"], summary["qor"]) == (
        "success",
        "attention",
        91.0,
    )


def test_missing_evidence_is_unknown(tmp_path):
    package = _package(tmp_path, flow={})

    summary = operations.package_report(package)["summary"]

    assert (summary["flow_status"], summary["checklist_status"], summary["qor"]) == (
        "unknown",
        "unknown",
        "unknown",
    )
    assert summary["reasons"]["checklist"] == summary["reasons"]["qor"] == "missing"


def test_design_inputs_are_fingerprinted_but_not_packed(tmp_path):
    package = _package(tmp_path, flow=CURRENT_FLOW)

    report = operations.package_report(package)

    assert report["design_inputs"] == {
        "w/origin/pre_CTS/TYP.tcl": hashlib.sha256(b"create_clock clk\n").hexdigest(),
        "w/origin/top.v": hashlib.sha256(RTL.encode()).hexdigest(),
    }
    assert set(report["inputs"]) == {"ecc.toml", "project.json"}
    with operations.read_package(package) as (archive, manifest):
        assert not any("origin" in name for name in archive.getnames())
        assert not any("origin" in entry["path"] for entry in manifest["files"])
    assert report["verification"] == {"status": "pass", "package": str(package), "errors": []}


def test_different_rtl_gives_different_design_inputs(tmp_path):
    first = _package(tmp_path / "a", flow=CURRENT_FLOW)
    second = _package(tmp_path / "b", flow=CURRENT_FLOW, rtl=RTL + "// changed\n")

    one, two = (operations.package_report(package) for package in (first, second))

    assert one["inputs"]["ecc.toml"] == two["inputs"]["ecc.toml"]
    assert one["design_inputs"]["w/origin/top.v"] != two["design_inputs"]["w/origin/top.v"]


def test_a_workspace_without_origin_has_no_design_inputs(tmp_path):
    package = _package(tmp_path, flow=CURRENT_FLOW, rtl=None)

    report = operations.package_report(package)

    assert report["design_inputs"] == {}
    assert report["verification"]["status"] == "pass"


@pytest.mark.parametrize(
    "design_inputs", [["w/origin/top.v"], {"w/origin/top.v": "not-a-digest"}, {"w/origin/top.v": 1}]
)
def test_verify_rejects_a_malformed_design_inputs_section(tmp_path, design_inputs):
    import io
    import tarfile

    package = _package(tmp_path, flow=CURRENT_FLOW)
    with operations.read_package(package) as (_archive, manifest):
        pass
    manifest["design_inputs"] = design_inputs
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(package) as source, tarfile.open(tampered, "w:gz") as target:
        for member in source.getmembers():
            if member.name == "./manifest.json":
                data = json.dumps(manifest).encode()
                member.size = len(data)
                target.addfile(member, io.BytesIO(data))
            else:
                target.addfile(member, source.extractfile(member) if member.isfile() else None)

    result = operations.verify_package(tampered)

    assert result["status"] == "fail"
    assert result["errors"] == ["manifest: invalid design_inputs"]


@pytest.mark.parametrize("output", ["outdir", ""], ids=["a directory", "empty"])
def test_export_to_a_directory_is_a_usage_error(tmp_path, monkeypatch, output):
    project = tmp_path / "project"
    _workspace(project, flow=CURRENT_FLOW)
    (project / "outdir").mkdir()
    monkeypatch.chdir(project)

    result = CliRunner().invoke(
        app,
        [
            "reproducible",
            "export",
            "--project",
            str(project),
            "--workspace",
            "w",
            "--output",
            output,
        ],
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.startswith("--output must name the package file, not a directory: ")
    assert "Traceback" not in result.stderr
    assert sorted(path.name for path in project.iterdir()) == [
        "ecc.toml",
        "outdir",
        "project.json",
        "w",
    ]


def test_the_text_report_counts_the_inputs(tmp_path):
    package = _package(tmp_path, flow=CURRENT_FLOW, checklist=CURRENT_CHECKLIST, qor=CURRENT_QOR)

    result = CliRunner().invoke(app, ["reproducible", "report", "--package", str(package)])

    assert result.exit_code == 0
    assert "inputs: 2 design_inputs: 2" in result.stdout
    assert "flow: success checklist: passed qor: 99.75 violations: unknown" in result.stdout
