import hashlib
import io
import json
from copy import deepcopy
from email.message import Message
from unittest.mock import Mock, call
from urllib.error import HTTPError, URLError

import pytest

from ecc_agent.cloud.client import CloudClient, CloudHTTPError
from ecc_agent.cloud.tools import CloudTools
from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import OutputBudgeter, PolicyTier
from ecc_agent.tools.schema import CANONICAL_TOOLS

_PROJECT = {"projectId": "proj alpha"}
_WS = {**_PROJECT, "workspaceId": "base"}
_BASE = "/api/projects/proj%20alpha"
_WORKSPACE = _BASE + "/workspaces/base"
_VARIANTS = [{"sets": ["cts.max_fanout=12"]}, {"suffix": "low", "label": "Low", "sets": []}]
_SWEEP = {**_WS, "prefix": "cand_sweep", "variants": _VARIANTS}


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
            "sweep_create",
            _SWEEP,
            "POST",
            _WORKSPACE + "/sweep",
            {
                "body": {
                    "prefix": "cand_sweep",
                    "variants": _VARIANTS,
                    "aiCandidate": True,
                    "skipDisplayPlots": True,
                    "runImmediately": False,
                }
            },
        ),
        (
            "sweep_create",
            {
                **_SWEEP,
                "from": "cts",
                "to": "sta",
                "runImmediately": True,
                "skipDisplayPlots": False,
            },
            "POST",
            _WORKSPACE + "/sweep",
            {
                "body": {
                    "prefix": "cand_sweep",
                    "variants": _VARIANTS,
                    "from": "cts",
                    "to": "sta",
                    "aiCandidate": True,
                    "skipDisplayPlots": False,
                    "runImmediately": True,
                }
            },
        ),
        (
            "sweep_compare",
            {**_WS, "candidateIds": ["cand_a", "cand_b"], "objectives": ["wns", "wirelength"]},
            "GET",
            _WORKSPACE + "/sweep-compare",
            {"query": {"candidates": "cand_a,cand_b", "objectives": "wns,wirelength"}},
        ),
        (
            "sweep_compare",
            {**_WS, "candidateIds": ["cand_a"]},
            "GET",
            _WORKSPACE + "/sweep-compare",
            {"query": {"candidates": "cand_a"}},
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


@pytest.mark.parametrize(
    ("method", "args", "error"),
    [
        ("sweep_create", {**_SWEEP, "prefix": "sweep"}, "cand_"),
        ("sweep_create", {**_SWEEP, "variants": _VARIANTS[:1]}, "two to six"),
        (
            "sweep_create",
            {**_SWEEP, "variants": [{"sets": []}, {"suffix": "v1", "sets": []}]},
            "Duplicate target",
        ),
        ("sweep_compare", {**_WS, "candidateIds": ["../base"]}, "Invalid workspace ID"),
    ],
)
def test_cloud_sweep_validation_precedes_http(cloud, method, args, error):
    tools, client = cloud
    with pytest.raises(ValueError, match=error):
        getattr(tools, method)(args)
    client.request.assert_not_called()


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
    assert client.request("PUT", "/api/params", query={"q": "a+b"}, body={"sets": []}) == {
        "message": "private [redacted] error",
    }
    request = opener.open.call_args.args[0]
    assert request.full_url == "https://example.test/eda/api/params?q=a%2Bb"
    assert request.method == "PUT"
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


def test_cloud_files_list_search_read_and_put(cloud):
    tools, client = cloud
    client.request.side_effect = [
        {"files": ["ecc.toml", "rtl/a.v", "rtl/b.v"]},
        {"matches": [{"path": "rtl/a.v", "line": 2, "text": "needle", "column": 1}]},
        {"content": "one\nneedle\nthree\n"},
        {"content": "needle\n"},
        {"files": ["rtl/a.v"]},
    ]
    args = {**_PROJECT, "path": "rtl/a.v"}
    assert tools.file_list({**_PROJECT, "prefix": "rtl/", "maxResults": 1}) == {
        "files": ["rtl/a.v"],
        "truncated": True,
    }
    assert tools.file_list({**_PROJECT, "query": "needle"}) == {
        "matches": [{"path": "rtl/a.v", "line": 2, "text": "needle"}],
        "truncated": False,
    }
    assert tools.file_read({**args, "startLine": 2, "maxLines": 1, "maxBytes": 3}) == {
        "path": "rtl/a.v",
        "startLine": 2,
        "endLine": 2,
        "totalLines": 3,
        "truncated": True,
        "content": "nee",
        "contentSha256": hashlib.sha256(b"one\nneedle\nthree\n").hexdigest(),
    }
    assert tools.file_patch({**args, "oldText": "needle", "newText": "thread"}) == {
        "path": "rtl/a.v",
        "ok": True,
        "totalLines": 1,
        "replacements": 1,
        "addedLines": 1,
        "removedLines": 1,
        "baseSha256": hashlib.sha256(b"needle\n").hexdigest(),
        "nextSha256": hashlib.sha256(b"thread\n").hexdigest(),
    }
    assert client.request.call_args_list == [
        call("GET", _BASE + "/files"),
        call("GET", _BASE + "/files/search", query={"q": "needle"}),
        call("GET", _BASE + "/files/content", query={"path": "rtl/a.v"}),
        call("GET", _BASE + "/files/content", query={"path": "rtl/a.v"}, require_unredacted=True),
        call("PUT", _BASE + "/files/content", body={"path": "rtl/a.v", "content": "thread\n"}),
    ]
    with pytest.raises(ToolError, match="protected"):
        tools.file_patch({**args, "path": "project.json", "content": ""})


def test_cloud_sim_run_and_waveform(cloud):
    tools, client = cloud
    base = _BASE + "/simulations"
    runs = {"runs": [{"id": "recent", "hasWaveform": False}, {"id": "sim", "hasWaveform": True}]}
    client.request.side_effect = [
        {"files": ["rtl/source.v", "rtl/bench.sv", "rtl/pins.svh", "other.v"]},
        {"id": "sim"},
        runs,
        {"id": "sim", "stdout": "done"},
        runs,
        {
            "timescale": "1ns",
            "endTime": 10,
            "truncated": False,
            "signals": [
                {"id": "a", "fullPath": "tb.clk", "width": 1, "kind": "wire"},
                {"id": "b", "fullPath": "tb.data", "width": 2, "kind": "wire"},
            ],
            "changesBySignalId": {
                "a": [{"time": 1, "value": "1"}],
                "b": [{"time": 0, "value": "00"}, {"time": 7, "value": "xz"}],
            },
        },
    ]
    assert tools.sim_run({**_PROJECT, "testbench": "rtl/bench.sv", "topModule": "bench"}) == {
        "id": "sim"
    }
    assert tools.sim_run({**_PROJECT, "action": "list"}) == runs
    assert tools.sim_run({**_PROJECT, "action": "detail", "simId": "sim"})["stdout"] == "done"
    result = tools.waveform_inspect(
        {
            **_PROJECT,
            "signals": ["clk", "data"],
            "startTime": 3,
            "focusAnomalies": True,
            "maxSignals": 1,
            "maxTransitions": 1,
        }
    )
    assert result["signals"][0]["name"] == "tb.data"
    assert result["timeRange"] == {"start": 3, "end": 10}
    assert result["anomalies"] == [
        {"signal": "tb.data", "xCount": 1, "zCount": 1, "firstAnomalyTime": 7}
    ]
    assert client.request.call_args_list == [
        call("GET", _BASE + "/files"),
        call(
            "POST",
            base,
            body={"rtlFiles": ["rtl/source.v"], "testbench": "rtl/bench.sv", "topModule": "bench"},
        ),
        call("GET", base),
        call("GET", base + "/sim"),
        call("GET", base),
        call("GET", base + "/sim/waveform", query={"maxSignals": 256, "maxTransitions": 200000}),
    ]


@pytest.mark.parametrize(
    ("query", "args", "endpoint", "params"),
    [
        ("search", {"pinName": "a"}, "/search", {"q": "a"}),
        ("point", {"point": [-1, 4], "radius": 5}, "/hit-test", {"x": -1, "y": 4, "radius": 5}),
        ("net", {"netName": "clock"}, "/net-shapes", {"net": "clock"}),
        ("lvs", {}, "/lvs", None),
        ("timing", {}, "/timing", None),
        ("antenna", {}, "/antenna", None),
    ],
)
def test_cloud_geometry_queries(cloud, query, args, endpoint, params):
    tools, client = cloud
    tools.geometry_probe({**_WS, **args, "query": query})
    options = {"query": params} if params else {}
    client.request.assert_called_once_with("GET", _WORKSPACE + "/layout" + endpoint, **options)


def test_cloud_layout_summary_and_maps(cloud):
    tools, client = cloud
    base = _WORKSPACE + "/layout"
    client.request.side_effect = [
        [{"step": "cts"}],
        {"layers": []},
        {"categories": []},
        {"mesh": []},
    ]
    assert tools.geometry_probe(_WS) == {"snapshots": [{"step": "cts"}], "meta": {"layers": []}}
    assert tools.geometry_probe({**_WS, "query": "maps", "mapKind": "density"}) == {
        "maps": {"categories": []},
        "data": {"mesh": []},
    }
    assert client.request.call_args_list == [
        call("GET", base + "/snapshots"),
        call("GET", base + "/meta"),
        call("GET", base + "/maps"),
        call("GET", base + "/maps/data", query={"kind": "density"}),
    ]


def test_cloud_structured_log_modes(cloud):
    tools, client = cloud
    diag = {
        "flow": {
            "steps": [
                {
                    "stepId": "cts",
                    "state": "failed",
                    "errorExcerpt": "failed",
                    "notices": ["notice"],
                },
                {"stepId": "sta", "state": "succeeded", "notices": ["notice"]},
            ]
        }
    }
    client.request.side_effect = [diag, diag, {"content": "normal\nerror: no clocks\n"}]
    assert tools.read_log({**_WS, "events": True, "level": "error", "stepId": "cts"}) == [
        {
            "type": "step.finished",
            "level": "error",
            "step": "cts",
            "status": "failed",
            "excerpt": "failed",
        },
    ]
    result = tools.read_log({**_WS, "stepId": "cts", "errorsOnly": True})
    assert result[-1] == {"step": "cts", "level": "error", "text": "error: no clocks"}
    assert client.request.call_args_list == [
        call("GET", _WORKSPACE + "/diagnostics"),
        call("GET", _WORKSPACE + "/diagnostics"),
        call("GET", _WORKSPACE + "/steps/cts/log", query={"maxBytes": 16384}),
    ]


def test_cloud_geometry_uses_snapshot_and_map_catalog_on_strict_servers(cloud):
    tools, client = cloud
    base = _WORKSPACE + "/layout"
    snapshots = {"snapshots": [{"stepId": "placement"}, {"stepId": "routing"}]}
    meta = {"layers": [{"layerId": 7}]}
    catalog = {
        "categories": [
            {"stepId": "placement", "categoryId": "density_map", "items": [{"file": "cells.csv"}]},
        ]
    }
    client.request.side_effect = [
        snapshots,
        CloudHTTPError(400),
        meta,
        CloudHTTPError(400),
        snapshots,
        meta,
        {"hits": []},
        CloudHTTPError(400),
        snapshots,
        {"items": []},
        catalog,
        CloudHTTPError(400),
        {"cells": []},
    ]
    assert tools.geometry_probe(_WS) == {"snapshots": snapshots, "meta": meta}
    assert tools.geometry_probe({**_WS, "query": "point", "point": [2, 3]}) == {"hits": []}
    assert tools.geometry_probe({**_WS, "query": "search", "name": "ck"}) == {"items": []}
    assert tools.geometry_probe({**_WS, "query": "maps", "mapKind": "density_map"}) == {
        "maps": catalog,
        "data": {"cells": []},
    }
    assert call("GET", base + "/meta", query={"step": "routing"}) in client.request.call_args_list
    assert (
        call(
            "GET",
            base + "/hit-test",
            query={
                "step": "routing",
                "x": 2,
                "y": 3,
                "tolerance": 0,
                "layers": "7",
            },
        )
        in client.request.call_args_list
    )
    assert call("GET", base + "/search", query={"q": "ck", "step": "routing"}) in (
        client.request.call_args_list
    )
    client.request.assert_called_with(
        "GET",
        base + "/maps/data",
        query={"step": "placement", "category": "density_map", "item": "cells.csv"},
    )


def test_cloud_full_patch_rejects_binary_and_can_create_text(cloud):
    tools, client = cloud
    args = {**_PROJECT, "path": "rtl/a.v", "content": "module a; endmodule\n"}
    client.request.return_value = {"content": "a\0b"}
    with pytest.raises(ToolError, match="Binary"):
        tools.file_patch(args)
    client.request.assert_called_once_with(
        "GET",
        _BASE + "/files/content",
        query={"path": "rtl/a.v"},
        require_unredacted=True,
    )
    client.request.side_effect = [CloudHTTPError(404), {}]
    assert tools.file_patch(args)["ok"] is True
    client.request.assert_called_with(
        "PUT",
        _BASE + "/files/content",
        body={"path": "rtl/a.v", "content": args["content"]},
    )


def test_http_exact_edit_rejects_redacted_content(monkeypatch):
    client = CloudClient("https://example.test/eda", "ecc_pat_private")
    opener = Mock()
    opener.open.return_value = io.BytesIO(b'{"content":"ecc_pat_private"}')
    monkeypatch.setattr(client, "_opener", opener)
    with pytest.raises(ToolError, match="redacted text") as caught:
        client.request("GET", "/api/files/content", require_unredacted=True)
    assert "ecc_pat_private" not in str(caught.value)


def test_cloud_fastcheck_and_guarded_patch_preview(cloud):
    tools, client = cloud
    options = {
        "rtlFiles": ["a.v"],
        "topModule": "top",
        "engines": ["slang"],
        "overrides": [{"path": "a.v", "content": "module top; endmodule"}],
    }
    assert tools.fastcheck({**_PROJECT, **options}) == client.request.return_value
    client.request.assert_called_once_with("POST", _BASE + "/fastcheck", body=options)
    client.request.return_value = {"content": ""}
    patch = {
        "path": "a.v",
        "content": "new",
        "dryRun": True,
        "baseSha256": hashlib.sha256(b"").hexdigest(),
    }
    assert tools.file_patch({**_PROJECT, **patch})["dryRun"]
    client.request.assert_called_with("PUT", _BASE + "/files/content", body=patch)
