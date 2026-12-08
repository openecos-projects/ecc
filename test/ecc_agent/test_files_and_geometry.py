import hashlib
import json
import os
from unittest.mock import Mock, call

import pytest

from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import PolicyTier
from ecc_agent.tools.local_mutate import LocalMutate
from ecc_agent.tools.local_read import LocalRead
from ecc_agent.tools.runner import EccSubprocessRunner


@pytest.fixture
def project(tmp_path):
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl/top.sv").write_bytes("módulo\r\nINPUT a,\r\ninput b\r\n".encode())
    (tmp_path / "rtl/net.bin").write_bytes(b"bits")
    (tmp_path / "rtl/bin.v").write_bytes(b"a\0b")
    for name in ("workspaces", ".ecc-agent-sim", ".git"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "hidden.v").write_text("input")
    (tmp_path / "rtl/link.v").symlink_to("top.sv")
    (tmp_path / "project.json").write_text(
        json.dumps(
            {
                "workspaces": [{"workspace_id": "base", "workspace_path": "workspaces/base"}],
            }
        )
    )
    return tmp_path


@pytest.fixture
def agent(project):
    return LocalRead(project, Mock(spec=EccSubprocessRunner), {"chipgeom_probe_cli": "/bin/probe"})


@pytest.fixture
def writer(agent):
    return LocalMutate(agent, PolicyTier.WORKSPACE_WRITE)


def test_file_list_and_case_insensitive_search(agent):
    assert agent.file_list({"prefix": "rtl/"}) == {
        "files": ["rtl/bin.v", "rtl/top.sv"],
        "truncated": False,
    }
    assert agent.file_list({"query": "input", "maxResults": 1}) == {
        "matches": [{"path": "rtl/top.sv", "line": 2, "text": "INPUT a,"}],
        "truncated": True,
    }


def test_line_and_utf8_slicing(agent, project):
    assert agent.file_read({"path": "rtl/top.sv", "startLine": 2, "maxLines": 1}) == {
        "path": "rtl/top.sv",
        "startLine": 2,
        "endLine": 2,
        "totalLines": 3,
        "truncated": True,
        "content": "INPUT a,\r\n",
        "contentSha256": hashlib.sha256((project / "rtl/top.sv").read_bytes()).hexdigest(),
    }
    assert agent.file_read({"path": "rtl/top.sv", "maxBytes": 2})["content"] == "m"


@pytest.mark.parametrize("path", ["../rtl/top.sv", "rtl/../rtl/top.sv", "rtl/bin.v", "rtl/link.v"])
def test_file_read_and_patch_reject_unsafe_inputs(agent, writer, path):
    with pytest.raises(ValueError):
        agent.file_read({"path": path})
    with pytest.raises(ValueError):
        writer.file_patch({"path": path, "content": "foo"})


def test_file_patch_exact_and_full_content(writer, project):
    path = project / "rtl/top.sv"
    path.chmod(0o640)
    args = {"path": "rtl/top.sv", "oldText": "INPUT a,\r\n", "newText": "input aa,\r\n"}
    before = path.read_bytes()
    assert writer.file_patch(args) == {
        "path": "rtl/top.sv",
        "ok": True,
        "replacements": 1,
        "addedLines": 1,
        "removedLines": 1,
        "baseSha256": hashlib.sha256(before).hexdigest(),
        "nextSha256": hashlib.sha256(before.replace(b"INPUT a,", b"input aa,")).hexdigest(),
        "totalLines": 3,
    }
    assert path.read_bytes().decode() == "módulo\r\ninput aa,\r\ninput b\r\n"
    assert path.stat().st_mode & 0o777 == 0o640
    with pytest.raises(ToolError, match="not found"):
        writer.file_patch(args)
    replace = {"path": args["path"], "oldText": "input ", "newText": "output "}
    with pytest.raises(ToolError, match="appears 2 times"):
        writer.file_patch(replace)
    assert writer.file_patch({**replace, "replaceAll": True})["replacements"] == 2
    assert writer.file_patch({"path": args["path"], "content": ""})["totalLines"] == 0


@pytest.mark.parametrize("path", ["ecc.toml", "project.json"])
def test_protected_config(writer, path):
    with pytest.raises(ToolError, match="protected"):
        writer.file_patch({"path": path, "content": ""})


def test_patch_forms_are_exclusive(writer):
    with pytest.raises(ToolError, match="Provide content or"):
        writer.file_patch({"path": "rtl/top.sv", "content": "", "oldText": "a", "newText": "b"})


def test_geometry_probe_forwards_flags_and_uses_newest_manifest(agent, project):
    workspace = project / "workspaces/base"
    workspace.mkdir()
    first = workspace / "manifest.json"
    first.touch()
    os.utime(first, (1, 1))
    latest = workspace / "geometry-manifest.json"
    latest.touch()
    agent.geometry_probe(
        {
            "workspaceId": "base",
            "name": "cell",
            "netName": "clk",
            "instanceName": "u0",
            "pinName": "Q",
            "layer": 0,
            "bbox": [-2, -1, 4, 8],
            "point": [1, 2.0],
            "radius": 0,
            "nearest": True,
        }
    )
    agent.runner.run.assert_called_once_with(
        "--manifest",
        str(latest),
        "--json",
        "--name",
        "cell",
        "--net-name",
        "clk",
        "--instance-name",
        "u0",
        "--pin-name",
        "Q",
        "--layer",
        "0",
        "--bbox",
        "-2",
        "-1",
        "4",
        "8",
        "--point",
        "1",
        "2",
        "--radius",
        "0",
        "--nearest",
        command=("/bin/probe",),
    )
    with pytest.raises(ToolError, match="integer coordinates"):
        agent.geometry_probe({"manifestPath": str(latest), "point": [1.5, 2]})
    agent.optional_tools.clear()
    assert agent.geometry_probe({}) == {
        "available": False,
        "reason": "chipgeom-probe-cli not found on PATH",
    }


def test_diagnose_enriches_failure_notices_no_clock_and_events(agent, project):
    warning = {"type": "step.notice", "step": "cts", "level": "warning"}
    evidence = [{"level": "error", "line": 3, "text": "clock missing"}]
    detail = {"code": "density_ignored", "level": "warning", "message": "density ignored"}
    agent.runner.run.side_effect = [
        {"findings": ["failed", "notice"]},
        [
            {"no_clock": True, "no_clock_source": "config"},
            {
                "step": "cts",
                "status": "failed",
                "reason_log": "cts.log:3",
                "failure": {
                    "kind": "tool_error",
                    "code": "clock",
                    "summary": "clock missing",
                    "hint": "define clock",
                    "evidence": evidence,
                },
                "notices": ["density_ignored"],
                "notice_details": [detail],
            },
        ],
        [warning],
    ]
    assert agent.diagnose({"workspaceId": "base", "maxFindings": 1}) == {
        "findings": ["failed"],
        "no_clock": True,
        "no_clock_source": "config",
        "noClock": True,
        "noClockBudgetNs": 10.0,
        "noClockBudgetSource": "default_100mhz",
        "stepFailures": [
            {
                "step": "cts",
                "kind": "tool_error",
                "code": "clock",
                "reason": "clock missing",
                "reason_log": "cts.log:3",
                "hint": "define clock",
                "evidence": evidence,
            }
        ],
        "notices": [{"step": "cts", **detail}],
        "warningEvents": [warning],
    }
    base = ("--project", str(project), "--workspace", "base")
    assert agent.runner.run.call_args_list == [
        call("diagnose", "run", *base, "--json", accepted=(0, 6)),
        call("status", *base, "--json"),
        call("log", *base, "--events", "--json", "--level", "warning", "--limit", "20"),
    ]


def test_diagnose_status_is_best_effort(agent):
    agent.runner.run.side_effect = [
        {"stepFailures": [{"step": "existing"}]},
        ToolError("status unavailable"),
        [{"log_status": "no_events"}],
    ]
    assert agent.diagnose({"workspaceId": "base"}) == {"stepFailures": [{"step": "existing"}]}


def test_structured_logs_forward_cli_options(agent, project):
    agent.runner.run.return_value = [{"step": "cts", "failure": {"kind": "tool_error"}}]
    assert agent.read_log({"workspaceId": "base", "stepId": "cts", "errorsOnly": True}) == (
        agent.runner.run.return_value
    )
    base = ("--project", str(project), "--workspace", "base")
    agent.runner.run.assert_called_with(
        "log", *base, "--errors", "--json", "--limit", "30", "--", "cts"
    )
    agent.read_log({"workspaceId": "base", "events": True, "level": "info"})
    agent.runner.run.assert_called_with(
        "log", *base, "--events", "--json", "--limit", "30", "--level", "info"
    )
    with pytest.raises(ToolError, match="stepId"):
        agent.read_log({"workspaceId": "base", "errorsOnly": True})


def test_diagnose_uses_persisted_no_clock_when_status_omits_it(agent, project):
    home = project / "workspaces/base/home"
    home.mkdir(parents=True)
    (home / "params.toml").write_text("[flow]\nno_clock = true\n")
    agent.runner.run.side_effect = [{"status": "passed"}, [{"step": "synthesis"}], []]
    assert agent.diagnose({"workspaceId": "base"}) == {
        "status": "passed",
        "stepFailures": [],
        "notices": [],
        "no_clock": True,
        "noClock": True,
        "noClockBudgetNs": 10.0,
        "noClockBudgetSource": "default_100mhz",
    }
