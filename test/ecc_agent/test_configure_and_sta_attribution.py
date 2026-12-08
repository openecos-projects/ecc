import json
import sys
import tomllib
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from ecc_agent.cloud.tools import CloudTools
from ecc_agent.policy import PolicyTier
from ecc_agent.tools.diagnostics import enrich_diagnosis
from ecc_agent.tools.local_configure import project_configure
from ecc_agent.tools.local_project import LocalProject
from ecc_agent.tools.runner import EccSubprocessRunner
from ecc_agent.tools.schema import CANONICAL_TOOLS


def test_configure_policy():
    tools = {spec.name: spec for spec in CANONICAL_TOOLS}
    assert len(tools) == 28
    spec = tools["ecc_project_configure"]
    assert [spec.policy_for({"action": a}) for a in ("discover", "configure")] == [
        PolicyTier.READ_ONLY,
        PolicyTier.WORKSPACE_WRITE,
    ]


@pytest.mark.parametrize(
    ("rtl", "clocks", "resets", "no_clock", "mpc"),
    [
        (
            "module leaf #(parameter N=4)(input [N-1:0] x); endmodule\n"
            "module top(input logic aclk, reset_n); leaf #(.N(1)) child(.x(aclk)); endmodule",
            ["aclk"],
            ["reset_n"],
            False,
            False,
        ),
        (
            "module top(input [7:0] a,b, output [7:0] y); assign y=a+b; endmodule",
            [],
            [],
            True,
            False,
        ),
        (
            "module top(clock, reset, io_in, io_out, io_oe); input clock, reset;"
            "input [65:0] io_in;"
            "output [65:0] io_out, io_oe; endmodule",
            ["clock"],
            ["reset"],
            False,
            True,
        ),
    ],
)
def test_discover(tmp_path, rtl, clocks, resets, no_clock, mpc):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_text(rtl)
    result = project_configure(LocalProject(tmp_path, None), Mock(), {"action": "discover"})
    assert result["rtlFiles"] == ["rtl/top.sv"]
    assert result["recommendedTopModule"] == "top"
    assert [m for m in result["modules"] if m["topCandidate"]] == [
        {
            "name": "top",
            "clockPorts": clocks,
            "resetPorts": resets,
            "topCandidate": True,
            "mpc66Detected": mpc,
        }
    ]
    assert (
        result["recommendedClockPorts"],
        result["recommendedNoClock"],
        result["mpc66Detected"],
    ) == (
        clocks,
        no_clock,
        mpc,
    )


def test_configure_preview_apply_and_reuse(tmp_path, minimal_ics55_pdk_factory, monkeypatch):
    monkeypatch.setenv("ECC_PDK_ROOT", str(minimal_ics55_pdk_factory(tmp_path / "pdk")))
    root = tmp_path / "chip"
    runner = EccSubprocessRunner((sys.executable, "-m", "chipcompiler.cli.main"), Path.cwd())
    runner.run("init", str(root), plain=True)
    (root / "rtl").mkdir(exist_ok=True)
    (root / "rtl/alu.v").write_text("module alu(input a, output y); assign y=a; endmodule")

    def snapshot():
        return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}

    project = LocalProject(root, None)
    args = {
        "action": "configure",
        "topModule": "alu",
        "noClock": True,
        "frequencyMhz": 80,
        "flowPreset": "syn_sta",
        "rtlFiles": ["rtl/alu.v"],
    }
    before = snapshot()
    preview = project_configure(project, runner, {**args, "dryRun": True, "runFlow": True})
    assert snapshot() == before
    assert preview == {
        "dryRun": True,
        "workspaceId": "baseline",
        "willCreateWorkspace": True,
        "runFlow": True,
        "fromStep": "synthesis",
        "toStep": "harden",
        "proposedConfig": {
            "topModule": "alu",
            "clockPort": None,
            "frequencyMhz": 80,
            "flowPreset": "syn_sta",
            "noClock": True,
            "rtlFiles": ["rtl/alu.v"],
            "externalTimingInput": None,
        },
    }
    project_configure(project, runner, args)
    doc = tomllib.loads((root / "ecc.toml").read_text())
    assert doc["design"] == {
        "name": "chip",
        "top": "alu",
        "frequency_mhz": 80,
        "rtl": ["rtl/alu.v"],
    }
    assert doc["flow"]["no_clock"] is True
    updated = LocalProject(root, None)
    assert updated.workspace("baseline").is_dir()
    assert updated.manifest["base_design"]["top_module"] == "alu"
    capture = Mock()
    project_configure(updated, capture, {"action": "configure", "runFlow": True, "toStep": "sta"})
    assert capture.run.call_args == call(
        "run",
        "--project",
        str(root),
        "--workspace",
        "baseline",
        "--from",
        "synthesis",
        "--to",
        "sta",
        "--plain",
        plain=True,
        timeout=3600,
    )


@pytest.mark.parametrize(
    ("cell", "net", "check", "category"),
    [
        (3, 1, "setup", "logic_dominated"),
        (1, 3, "setup", "interconnect_dominated"),
        (3, 1, "hold", "hold_violation"),
    ],
)
def test_sta_artifact_attribution(tmp_path, cell, net, check, category):
    analysis = tmp_path / "sta_ecc/analysis"
    analysis.mkdir(parents=True)
    path = {
        "issue_id": "p",
        "analysis_type": check,
        "slack_ns": -0.1,
        "dominant_stages": [
            {"kind": "cell_arc", "incremental_delay_ns": cell},
            {"kind": "net_arc", "incremental_delay_ns": net, "fanout": 9},
        ],
    }
    (analysis / "sta_timing_issues.json").write_text(json.dumps({"issues": [path] * 7}))
    result = {}
    enrich_diagnosis(result, Mock(), [], tmp_path, tmp_path / "ecc.toml")
    rows = result["staAttribution"]
    assert (
        rows
        == [
            dict(
                pathId="p",
                logicLevels=1,
                cellDelayNs=cell,
                netDelayNs=net,
                netDelayRatio=net / 4,
                maxFanout=9,
                bottleneckCategory=category,
                hint=rows[0]["hint"],
            )
        ]
        * 5
    )
    assert rows[0]["hint"]


@pytest.mark.parametrize(("active", "expected"), [(True, "active2"), (False, "finished2")])
def test_cloud_workspace_jobs(active, expected):
    client = Mock()
    tools = CloudTools(client, PolicyTier.READ_ONLY)
    scope = {"projectId": "project", "workspaceId": "baseline"}
    jobs = [
        {**scope, "id": "finished1", "status": "failed", "queuedAt": "05", "finishedAt": "06"},
        {**scope, "id": "finished2", "status": "completed", "queuedAt": "03", "finishedAt": "07"},
        {**scope, "projectId": "other", "id": "foreign", "status": "running", "queuedAt": "09"},
    ]
    if active:
        jobs.extend(
            {**scope, "id": f"active{i}", "status": "running", "queuedAt": f"0{i}"} for i in (1, 2)
        )
    client.request.side_effect = [jobs, {"id": expected}, "output"]
    assert tools.job_status({**scope, "tail": True}) == {"job": {"id": expected}, "logs": "output"}
    assert client.request.call_args_list == [
        call("GET", "/api/jobs", query=scope),
        call("GET", "/api/jobs/" + expected),
        call("GET", f"/api/jobs/{expected}/logs", query={"tail": "true", "maxBytes": 16384}),
    ]


def test_cloud_configure_routes():
    client = Mock()
    cloud = CloudTools(client, PolicyTier.WORKSPACE_WRITE)
    client.request.side_effect = [
        {"suggested": "alu"},
        {"manifest": {"base_design": {"top_module": "old"}}, "workspaces": []},
        {"dryRun": True},
    ]
    selector = {"projectId": "p"}
    assert cloud.project_configure(
        {**selector, "action": "discover", "rtlFiles": ["rtl/alu.v"]}
    ) == {
        "suggested": "alu",
        "currentConfig": {"top_module": "old"},
        "workspaces": [],
    }
    assert cloud.project_configure({**selector, "action": "configure", "dryRun": True}) == {
        "dryRun": True
    }
    assert client.request.call_args_list == [
        call("POST", "/api/projects/p/hdl/discover", body={"rtlPaths": ["rtl/alu.v"]}),
        call("GET", "/api/projects/p"),
        call("POST", "/api/projects/p/configure", body={"dryRun": True}),
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"frequencyMhz": 0},
        {"frequencyMhz": float("nan")},
        {"clockPort": "clk", "noClock": True},
        {"rtlFiles": ["../chip.v"]},
    ],
)
def test_invalid_config_precedes_writes(tmp_path, changes):
    runner = Mock()
    with pytest.raises(ValueError):
        project_configure(LocalProject(tmp_path, None), runner, {"action": "configure", **changes})
    runner.run.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_stage_only_diagnosis_retains_attribution_within_wire_budget(tmp_path):
    result = {
        "criticalPaths": [
            {
                "pathId": "p",
                "stages": [{"kind": "cell_arc", "incremental_delay_ns": 0.25} for _ in range(500)],
            }
        ]
    }
    enrich_diagnosis(result, Mock(), [], tmp_path, tmp_path / "ecc.toml")
    assert result["criticalPaths"] == [{"pathId": "p", "stageCount": 500}]
    assert result["staAttribution"][0]["cellDelayNs"] == 125
    assert result["staAttribution"][0]["logicLevels"] == 500
