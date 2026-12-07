import io
import json
from copy import deepcopy
from email.message import Message
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from ecc_agent.cloud.client import CloudClient
from ecc_agent.cloud.tools import CloudTools
from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import OutputBudgeter, PolicyTier
from ecc_agent.tools.schema import CANONICAL_TOOLS

_PROJECT = {"projectId": "proj alpha"}
_WS = {**_PROJECT, "workspaceId": "base"}
_BASE = "/api/projects/proj%20alpha"
_WORKSPACE = _BASE + "/workspaces/base"


@pytest.fixture
def cloud():
    client = Mock(spec=CloudClient)
    return CloudTools(client, PolicyTier.CANDIDATE), client


def test_all_canonical_tools_have_a_cloud_handler(cloud):
    tools, _ = cloud
    assert all(callable(getattr(tools, spec.name[4:])) for spec in CANONICAL_TOOLS)


@pytest.mark.parametrize(
    ("name", "args", "method", "path", "options"),
    [
        ("list_projects", {}, "GET", "/api/projects", {}),
        ("project_info", _PROJECT, "GET", _BASE, {}),
        ("workspace_status", _WS, "GET", _WORKSPACE + "/overview", {}),
        (
            "diagnose",
            {**_WS, "includeMpc": True, "maxFindings": 4},
            "GET",
            _WORKSPACE + "/diagnostics",
            {"query": {"includeMpc": "true", "maxFindings": 4}},
        ),
        ("read_report", _WS, "GET", _WORKSPACE + "/overview", {}),
        (
            "read_report",
            {**_WS, "stepId": "lec@synthesis"},
            "GET",
            _WORKSPACE + "/steps/lec%40synthesis",
            {},
        ),
        ("read_report", {**_WS, "report": "signoff"}, "GET", _WORKSPACE + "/signoff/inspect", {}),
        (
            "read_log",
            {**_WS, "stepId": "cts"},
            "GET",
            _WORKSPACE + "/steps/cts/log",
            {"query": {"offset": 0, "maxBytes": 16384}},
        ),
        (
            "read_log",
            {**_WS, "query": "hold & setup"},
            "GET",
            _WORKSPACE + "/logs/search",
            {"query": {"q": "hold & setup"}},
        ),
        ("param_list", _PROJECT, "GET", "/api/system/param-catalog", {}),
        (
            "param_diff",
            {**_WS, "step": "cts"},
            "GET",
            _WORKSPACE + "/params",
            {"query": {"all": "false", "step": "cts"}},
        ),
        ("mpc_validate", _PROJECT, "POST", _BASE + "/mpc/validate", {"body": {}}),
        (
            "compare_workspaces",
            {**_WS, "otherWorkspaceId": "cand_x"},
            "GET",
            _WORKSPACE + "/compare",
            {"query": {"other": "cand_x"}},
        ),
        (
            "candidate_create",
            {**_WS, "candidateId": "cand_x", "sets": ["cts.max_fanout=12"]},
            "POST",
            _WORKSPACE + "/candidates",
            {
                "body": {
                    "candidateId": "cand_x",
                    "sets": ["cts.max_fanout=12"],
                    "skipDisplayPlots": True,
                }
            },
        ),
        (
            "candidate_adopt",
            {**_WS, "candidateId": "cand_x", "dryRun": True},
            "POST",
            _WORKSPACE + "/candidates/cand_x/adopt",
            {"body": {"dryRun": True}},
        ),
        (
            "param_apply",
            {**_WS, "unsets": ["cts.max_fanout"]},
            "PATCH",
            _WORKSPACE + "/params",
            {"body": {"sets": [], "unsets": ["cts.max_fanout"]}},
        ),
        ("macro_manage", {**_WS, "action": "show"}, "GET", _WORKSPACE + "/macros", {}),
    ],
)
def test_stage_two_routes(cloud, name, args, method, path, options):
    tools, client = cloud
    getattr(tools, name)(args)
    client.request.assert_called_once_with(method, path, **options)


def test_cloud_candidate_policy_and_job_polling(cloud):
    tools, client = cloud
    client.request.return_value = {
        "workspaces": [
            {"workspace_id": "cand_x", "source_workspace_id": "base"},
            {"workspace_id": "base"},
        ],
    }
    with pytest.raises(ToolError, match="not a candidate"):
        tools.candidate_run({**_PROJECT, "candidateId": "base"})
    tools.candidate_run({**_PROJECT, "candidateId": "cand_x", "only": "cts"})
    client.request.assert_called_with(
        "POST", _BASE + "/workspaces/cand_x/runs", body={"only": "cts"}
    )
    client.request.side_effect = [{"status": "running"}, {"text": "running cts"}]
    assert tools.job_status({"jobId": "123", "tail": True}) == {
        "job": {"status": "running"},
        "logs": {"text": "running cts"},
    }
    client.request.assert_called_with(
        "GET", "/api/jobs/123/logs", query={"tail": "true", "maxBytes": 16384}
    )


def test_cloud_capabilities_and_param_diff(cloud):
    tools, client = cloud
    client.request.side_effect = [{"id": "user"}, {"version": "ecc"}, {"params": [], "diff": [1]}]
    assert tools.capabilities({}) == {"user": {"id": "user"}, "runtime": {"version": "ecc"}}
    assert tools.param_diff(_WS) == [1]


def test_cloud_capabilities_compact_frame_pins_within_output_budget(cloud):
    tools, client = cloud
    names = [f"gpio[{index}]" for index in range(75)]
    pins = [
        {
            "name": name,
            "direction": "INOUT",
            "use": "SIGNAL",
            "ports": [
                {
                    "layer": layer,
                    "bbox": {
                        "xMin": 1200,
                        "yMin": index * 800,
                        "xMax": 1400,
                        "yMax": index * 800 + 400,
                    },
                }
                for layer in ("METAL1", "METAL2", "METAL3", "METAL4")
            ],
        }
        for index, name in enumerate(names)
    ]
    frame = {
        "id": "mpc-frame",
        "version": "1.0.0",
        "displayName": "MPC Frame",
        "contractVersion": "mpc66_v1",
        "available": True,
        "spec": {
            "designs": [{"id": "mpc-frame", "io_pins": {"number": 75, "list": pins}}],
        },
    }
    kit = {"id": "mpc-user-kit", "contractVersion": "mpc66_v1", "available": True}
    runtime = {
        "ecc": {"version": "1.0.0"},
        "pdks": [{"id": "ics55", "variant": "9T", "available": True}],
        "runner": {"available": True},
        "mpcs": [frame, kit],
        "status": "ready",
    }
    user = {"id": "user", "authMethod": "token"}
    client.request.side_effect = [user, runtime]
    original = deepcopy(runtime)
    budget = OutputBudgeter(16384)
    assert json.loads(budget.encode({"user": user, "runtime": runtime}))["truncated"] is True

    payload = budget.encode(tools.capabilities({}))

    assert len(payload.encode("utf-8")) < 8 * 1024
    assert json.loads(payload) == {
        "user": user,
        "runtime": {
            **original,
            "mpcs": [
                {
                    **frame,
                    "spec": {
                        "designs": [
                            {
                                "id": "mpc-frame",
                                "io_pins": {"number": 75, "sample": names[:8], "omitted": 67},
                            }
                        ],
                    },
                },
                kit,
            ],
        },
    }
    assert runtime == original


def test_cloud_capabilities_preserve_short_pin_lists(cloud):
    tools, client = cloud
    pins = [{"name": f"pin{index}", "bbox": [0, 0, 100, 100]} for index in range(10)]
    runtime = {"mpcs": [{"spec": {"designs": [{"io_pins": {"number": 10, "list": pins}}]}}]}
    user = {"id": "user"}
    expected = deepcopy({"user": user, "runtime": runtime})
    client.request.side_effect = [user, runtime]

    assert tools.capabilities({}) == expected


def test_macro_update_pins_revision_and_keeps_other_instances(cloud):
    tools, client = cloud
    previous = {"instance": "keep", "x": 1, "y": 2, "orientation": "R0"}
    updated = {"instance": "replace", "x": 2, "y": 4, "orientation": "MX"}
    client.request.return_value = {
        "workspaceRevision": 11,
        "macroLocationTcl": "placeInstance keep 1 2 R0\nplaceInstance replace 1 4 MX",
    }
    tools.macro_manage({**_WS, **updated, "action": "set"})
    client.request.assert_called_with(
        "PUT",
        _WORKSPACE + "/macros",
        body={
            "expectedRevision": 11,
            "placements": [previous, updated],
        },
    )
    tools.macro_manage({**_WS, "action": "import", "content": "placeInstance u0 1 2 R0"})
    client.request.assert_called_with(
        "PUT",
        _WORKSPACE + "/macros",
        body={
            "placements": [{"instance": "u0", "x": 1, "y": 2, "orientation": "R0"}],
        },
    )


def test_http_headers_base_path_and_response_redaction(monkeypatch):
    client = CloudClient("https://example.test/eda///", "ecc_pat_private")
    opener = Mock()
    opener.open.return_value = io.BytesIO(b'{"message":"private ecc_pat_private error"}')
    monkeypatch.setattr(client, "_opener", opener)
    assert client.request("PATCH", "/api/params", query={"q": "a+b"}, body={"sets": []}) == {
        "message": "private [redacted] error",
    }
    request = opener.open.call_args.args[0]
    assert request.full_url == "https://example.test/eda/api/params?q=a%2Bb"
    assert request.method == "PATCH"
    assert request.get_header("Authorization") == "Bearer ecc_pat_private"
    assert request.get_header("Accept") == "application/json"
    assert json.loads(request.data) == {"sets": []}


@pytest.mark.parametrize("status", [None, 302, 401, 500])
def test_http_failures_do_not_leak_credentials(monkeypatch, status):
    client = CloudClient("https://example.test/eda", "ecc_pat_private")
    opener = Mock()
    error = (
        URLError("ecc_pat_private")
        if status is None
        else HTTPError(
            client.url, status, "ecc_pat_private", Message(), io.BytesIO(b"ecc_pat_private")
        )
    )
    opener.open.side_effect = error
    monkeypatch.setattr(client, "_opener", opener)
    with pytest.raises(ToolError) as caught:
        client.request("GET", "/api/auth/me")
    assert "ecc_pat_private" not in str(caught.value)
