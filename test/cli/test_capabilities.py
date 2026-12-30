import json
import re

from chipcompiler.cli import main as cli_main
from chipcompiler.data.flow import catalog


def test_capabilities_text(capsys):
    assert cli_main.run(["capabilities"]) == 0
    header, *tools = capsys.readouterr().out.splitlines()
    assert re.fullmatch(rf"ECC capabilities \({len(tools)} tools, \d+ flows\)", header)
    entries = dict(line.removeprefix("  - ").split(": ", 1) for line in tools)
    assert {
        "ecc (first_party)",
        "placeopt (first_party)",
        "yosys (third_party)",
        "klayout (third_party)",
        "kepler_formal (third_party)",
    } <= entries.keys()
    assert {"placement.global@1", "clock.tree@1", "routing.detailed@1"} <= set(
        entries["placeopt (first_party)"].split(", ")
    )
    assert "synthesis.rtl@1" in entries["yosys (third_party)"]


def test_capabilities_json_preserves_manifest_schema(capsys):
    assert cli_main.run(["capabilities", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert {"flows", "default_plan"} <= payload.keys()
    assert payload["tools"]
    for tool in payload["tools"]:
        assert {"ownership", "provides"} <= tool.keys()
        assert not {"kind", "capabilities"} & tool.keys()


def test_capabilities_text_legacy_fallback(monkeypatch, capsys):
    tools = [
        {"tool_id": "old", "kind": "third_party", "capabilities": ["a", "b"]},
        {"tool_id": "empty", "provides": [], "capabilities": ["c"]},
        {"tool_id": "unversioned", "provides": [{"capability": "d"}]},
    ]
    monkeypatch.setattr(
        catalog, "build_capabilities_payload", lambda: {"tools": tools, "flows": []}
    )
    assert cli_main.run(["capabilities"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "ECC capabilities (3 tools, 0 flows)",
        "  - old (third_party): a, b",
        "  - empty (unknown): c",
        "  - unversioned (unknown): d",
    ]
