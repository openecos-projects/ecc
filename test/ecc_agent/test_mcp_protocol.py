import io
import json

import pytest

from ecc_agent import MCP_PROTOCOL_VERSIONS
from ecc_agent.mcp.protocol import serve
from ecc_agent.mcp.registry import Registry
from ecc_agent.mcp.server import Server
from ecc_agent.playbooks import load_playbooks
from ecc_agent.policy import OutputBudgeter, PolicyTier
from ecc_agent.tools.schema import CANONICAL_TOOLS, tool


def _request(method, params=None, request_id: int | str | None = 1):
    data = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        data["params"] = params
    if request_id is not None:
        data["id"] = request_id
    return data


def _exchange(server, *requests, framed=False):
    source = io.BytesIO()
    for request in requests:
        body = request if isinstance(request, bytes) else json.dumps(request).encode()
        if framed:
            source.write(f"Content-Length: {len(body)}\r\n\r\n".encode())
        source.write(body if framed else body + b"\n")
    source.seek(0)
    output = io.BytesIO()
    serve(source, output, server.dispatch)
    output.seek(0)
    if not framed:
        return list(map(json.loads, output.readlines()))
    responses = []
    while header := output.readline():
        size = int(header.split(b":", 1)[1])
        assert output.readline() == b"\r\n"
        responses.append(json.loads(output.read(size)))
    return responses


@pytest.fixture
def server():
    resources, prompts = load_playbooks()
    specs = (
        next(spec for spec in CANONICAL_TOOLS if spec.name == "ecc_macro_manage"),
        tool("large", "Generate sample output"),
    )
    tools = [
        (specs[0], lambda args: {"action": args["action"]}),
        (specs[1], lambda args: "工程" * 10000),
    ]
    return Server(Registry(tools, resources, prompts, PolicyTier.READ_ONLY, OutputBudgeter(1024)))


@pytest.mark.parametrize("framed", [False, True], ids=["newline", "content-length"])
def test_lifecycle_and_playbook_discovery(server, framed):
    responses = _exchange(
        server,
        _request("initialize", {"protocolVersion": "2024-11-05"}),
        _request("notifications/initialized", request_id=None),
        _request("ping"),
        _request("tools/list"),
        _request("resources/list"),
        _request("resources/read", {"uri": "ecc://playbooks/setup_and_pdk"}),
        _request("prompts/list"),
        _request("prompts/get", {"name": "playbook_setup_and_pdk"}),
        framed=framed,
    )
    init, ping, tools, resources, read, prompts, prompt = [row["result"] for row in responses]
    assert init["protocolVersion"] == "2024-11-05"
    assert init["capabilities"] == {"tools": {}, "resources": {}, "prompts": {}}
    assert ping == {}
    assert [item["name"] for item in tools["tools"]] == ["ecc_macro_manage", "ecc_large"]
    assert len(resources["resources"]) == len(prompts["prompts"]) == 9
    assert json.loads(read["contents"][0]["text"])["truncated"]
    assert prompt["messages"][0]["content"]["text"].startswith("# Set up a project")


def test_errors_notifications_and_policy(server):
    requests = [
        b"{",
        3,
        _request("initialize", {"protocolVersion": "unknown"}),
        _request("unsupported"),
        _request("tools/call", {"name": "missing"}),
        _request("tools/call", {"name": "ecc_macro_manage", "arguments": {"action": "set"}}),
        _request(
            "tools/call",
            {
                "name": "ecc_macro_manage",
                "arguments": {
                    "action": "set",
                    "workspaceId": "default",
                },
            },
        ),
        _request(
            "tools/call",
            {
                "name": "ecc_macro_manage",
                "arguments": {
                    "action": "show",
                    "workspaceId": "default",
                },
            },
        ),
        _request("tools/call", {"name": "ecc_large"}),
        _request("unsupported", request_id=None),
    ]
    results = _exchange(server, *requests)
    assert [row["error"]["code"] for row in results if "error" in row] == [
        -32700,
        -32600,
        -32601,
        -32602,
        -32602,
    ]
    assert results[2]["result"]["protocolVersion"] == MCP_PROTOCOL_VERSIONS[0]
    denied, allowed, large = [row["result"] for row in results[-3:]]
    assert denied["isError"] and "workspace-write" in denied["content"][0]["text"]
    assert allowed["isError"] is False
    assert json.loads(large["content"][0]["text"])["truncated"]


@pytest.mark.parametrize("count", [500, 1000], ids=["fits-before-escaping", "oversized"])
def test_quote_heavy_tool_result_fits_wire_budget(count):
    max_bytes = 16384
    rows = [{"key": "a", "value": '"a"'}] * count
    spec = next(spec for spec in CANONICAL_TOOLS if spec.name == "ecc_param_list")
    registry = Registry(
        [(spec, lambda args: rows)], [], [], PolicyTier.READ_ONLY, OutputBudgeter(max_bytes)
    )
    server = Server(registry)
    _exchange(server, _request("initialize", {"protocolVersion": "2024-11-05"}))
    request = _request(
        "tools/call",
        {"name": spec.name, "arguments": {"all": True}},
        request_id="d1735070-b64a-488e-b37f-62b535de1139",
    )
    output = io.BytesIO()
    serve(io.BytesIO(json.dumps(request).encode() + b"\n"), output, server.dispatch)

    wire = output.getvalue()
    assert len(wire) <= max_bytes
    preview = json.loads(json.loads(wire)["result"]["content"][0]["text"])
    assert preview["truncated"] is True
    assert preview["data"].startswith('[{"key":"a"')


def test_batch_omits_notifications(server):
    (response,) = _exchange(
        server, [_request("ping", request_id=None), _request("ping", request_id="ping")]
    )
    assert response == [{"jsonrpc": "2.0", "id": "ping", "result": {}}]


def test_canonical_tools_and_simulation_schema():
    resources, prompts = load_playbooks()
    registry = Registry(
        [(spec, lambda args: args) for spec in CANONICAL_TOOLS],
        resources,
        prompts,
        PolicyTier.READ_ONLY,
        OutputBudgeter(16384),
    )
    server = Server(registry)
    _, listed = _exchange(
        server, _request("initialize", {"protocolVersion": "2024-11-05"}), _request("tools/list")
    )
    listed_tools = {tool["name"] for tool in listed["result"]["tools"]}
    assert len(listed_tools) == 27
    assert {
        "ecc_fastcheck",
        "ecc_file_list",
        "ecc_file_read",
        "ecc_file_patch",
        "ecc_sim_run",
        "ecc_waveform_inspect",
        "ecc_geometry_probe",
        "ecc_sweep_create",
        "ecc_sweep_compare",
    } <= listed_tools
    assert "ecc://playbooks/rtl_sim_and_waveform" in registry.resources
    assert "playbook_rtl_sim_and_waveform" in registry.prompts
    responses = _exchange(
        server,
        *[
            _request("tools/call", {"name": name, "arguments": args})
            for name, args in [
                ("ecc_sim_run", {"action": "list"}),
                ("ecc_sim_run", {"action": "detail", "simId": "sample"}),
                ("ecc_sim_run", {}),
                ("ecc_file_patch", {"path": "rtl/a.v", "content": ""}),
                ("ecc_geometry_probe", {"point": [-1, 0.5]}),
                ("ecc_geometry_probe", {"bbox": [0, 0, 1, True]}),
                ("ecc_geometry_probe", {"point": [1]}),
            ]
        ],
    )
    assert [row["result"]["isError"] for row in responses[:5]] == [False, False, True, True, False]
    assert [row["error"]["code"] for row in responses[5:]] == [-32602, -32602]


@pytest.mark.parametrize(
    ("variants", "invalid_argument"),
    [
        ([{"sets": []}], "variants"),
        ([{"sets": []}] * 7, "variants"),
        ([{"sets": []}, "variant"], "variants[1]"),
        ([{"sets": []}, {"label": "missing sets"}], "variants[1]"),
        ([{"sets": [], "unknown": True}, {"sets": []}], "variants[0]"),
        ([{"sets": []}, {"sets": [42]}], "variants[1].sets[0]"),
        ([{"sets": []}, {"sets": ["cts.max_fanout=12"], "suffix": "cts"}], None),
    ],
)
def test_sweep_schema_validates_nested_object_arrays(variants, invalid_argument):
    spec = next(spec for spec in CANONICAL_TOOLS if spec.name == "ecc_sweep_create")
    server = Server(Registry([(spec, dict)], [], [], PolicyTier.CANDIDATE, OutputBudgeter(16384)))
    args = {"workspaceId": "base", "prefix": "cand_sweep", "variants": variants}
    _, response = _exchange(
        server,
        _request("initialize", {"protocolVersion": "2024-11-05"}),
        _request("tools/call", {"name": spec.name, "arguments": args}),
    )
    if invalid_argument is None:
        assert json.loads(response["result"]["content"][0]["text"]) == args
    else:
        assert response["error"] == {
            "code": -32602,
            "message": f"Invalid argument: {invalid_argument}",
        }
