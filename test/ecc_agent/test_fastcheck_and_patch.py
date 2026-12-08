import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from ecc_agent.main import _discover, _parser
from ecc_agent.mcp.registry import ToolError
from ecc_agent.policy import OutputBudgeter, PathGuard, PolicyTier, json_text
from ecc_agent.tools import local_fastcheck as lint
from ecc_agent.tools.local_files import file_patch, file_read
from ecc_agent.tools.local_project import LocalProject
from ecc_agent.tools.schema import CANONICAL_TOOLS


def test_schema():
    spec = next(tool for tool in CANONICAL_TOOLS if tool.name == "ecc_fastcheck")
    assert spec.required_policy == PolicyTier.READ_ONLY
    schema = spec.input_schema
    assert schema["required"] == [] and schema["additionalProperties"] is False
    properties = schema["properties"]
    assert set(properties) == {"projectId", "rtlFiles", "topModule", "engines", "overrides"}
    assert properties["overrides"]["items"] == {
        "type": "object",
        "properties": {"path": {"type": "string", "minLength": 1}, "content": {"type": "string"}},
        "required": ["path", "content"],
        "additionalProperties": False,
    }


def test_parse_diagnostics(tmp_path):
    file = str(tmp_path / "rtl" / "alu.v")
    result = lint.parse_slang(
        [
            {
                "severity": "error",
                "message": "expected expression",
                "code": "ExpectedExpression",
                "ranges": [
                    {"start": {"file": file, "line": 3, "column": 18}, "end": {"column": 21}}
                ],
            }
        ],
        tmp_path,
    )
    assert result == [
        {
            "engine": "slang",
            "severity": "error",
            "file": "rtl/alu.v",
            "line": 3,
            "column": 18,
            "endColumn": 21,
            "code": "ExpectedExpression",
            "message": "expected expression",
        }
    ]
    assert lint.parse_stderr(
        "verilator",
        f"%Warning-WIDTH: {file}:2:5: wrong width\n%Error: rtl/alu.v:8: malformed",
        tmp_path,
    ) == [
        {
            "engine": "verilator",
            "severity": "warning",
            "code": "WIDTH",
            "file": "rtl/alu.v",
            "line": 2,
            "column": 5,
            "message": "wrong width",
        },
        {
            "engine": "verilator",
            "severity": "error",
            "file": "rtl/alu.v",
            "line": 8,
            "message": "malformed",
        },
    ]


@pytest.mark.parametrize("engine", ["slang", "verilator"])
def test_real_lint_with_staged_overrides(tmp_path, monkeypatch, engine):
    suite = Path.home() / ".local/share/ecc/tools/oss-cad-suite/20261014"
    if (suite / "bin" / engine).exists():
        monkeypatch.setenv("CHIPCOMPILER_OSS_CAD_DIR", str(suite))
    if not lint.discover(engine):
        pytest.skip(f"{engine} unavailable")
    (tmp_path / "inputs/inc").mkdir(parents=True)
    (tmp_path / "inputs/inc/constants.svh").write_text("`define VALUE 1'b0\n")
    source = tmp_path / "inputs/source.sv"
    source.write_text(
        '`include "constants.svh"\nmodule top(output wire y); assign y = `VALUE; endmodule\n'
    )
    (tmp_path / "inputs/source.f").write_text("+incdir+inc\nsource.sv\n")
    (tmp_path / "ecc.toml").write_text('[design]\ntop = "top"\nrtl = ["inputs/source.f"]\n')
    (tmp_path / "inputs/broken.sv").write_text("unselected invalid source")

    def snapshot():
        return {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    project = LocalProject(tmp_path, None)
    args = {"engines": [engine]}
    valid = lint.fastcheck(project, args)
    assert valid["passed"] and valid["availableEngines"] == [engine], valid
    assert valid["checkedFiles"] == ["inputs/source.sv"]
    result = lint.fastcheck(
        project,
        {
            **args,
            "overrides": [
                {"path": "inputs/source.sv", "content": "module top; assign = ; endmodule\n"}
            ],
        },
    )
    assert not result["passed"] and result["errorCount"] > 0
    assert result["diagnostics"][0]["file"] == "inputs/source.sv"
    assert result["diagnostics"][0]["line"] == 1
    assert snapshot() == before


def test_missing_engines_and_override_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(lint, "discover", lambda _: None)
    project = LocalProject(tmp_path, None)
    result = lint.fastcheck(project, {})
    assert result["passed"] and result["fallbackUsed"]
    assert result["availableEngines"] == result["diagnostics"] == []
    for path in ("../test.v", "ecc.toml", "sym.v"):
        if path == "sym.v":
            (tmp_path / path).symlink_to("../test.v")
        with pytest.raises(ValueError):
            lint.fastcheck(project, {"overrides": [{"path": path, "content": ""}]})


def test_stderr_fallback_retains_totals_within_wire_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(lint, "discover", lambda _: "/bin/slang")
    stderr = ("rtl/top.sv:2:3: error: " + '"\\' * 250 + "\n") * 500
    run = Mock(return_value=subprocess.CompletedProcess([], 1, stderr=stderr))
    monkeypatch.setattr(subprocess, "run", run)
    result = lint.fastcheck(
        LocalProject(tmp_path, None),
        {"engines": ["slang"], "overrides": [{"path": "rtl/top.sv", "content": ""}]},
    )
    assert run.call_args.kwargs["timeout"] == 15
    assert result["errorCount"] == 500 and 0 < len(result["diagnostics"]) < 500
    assert OutputBudgeter().encode(result) == json_text(result)


def test_guarded_preview_and_apply(tmp_path):
    guard = PathGuard(tmp_path)
    path = tmp_path / "top.sv"
    original = b"one\r\ntwo"
    path.write_bytes(original)
    base = hashlib.sha256(original).hexdigest()
    after = hashlib.sha256(b"one\r\nthree").hexdigest()
    assert file_read(guard, {"path": path.name, "maxBytes": 1})["contentSha256"] == base
    args = {"path": path.name, "oldText": "two", "newText": "three", "baseSha256": base.upper()}
    expected = {
        "path": path.name,
        "baseSha256": base,
        "nextSha256": after,
        "addedLines": 1,
        "removedLines": 1,
    }
    assert file_patch(guard, {**args, "dryRun": True}) == {
        **expected,
        "changed": True,
        "dryRun": True,
        "unifiedDiff": (
            "--- a/top.sv\n+++ b/top.sv\n@@ -1,2 +1,2 @@\n one\r\n"
            "-two\n\\ No newline at end of file\n+three\n\\ No newline at end of file\n"
        ),
    }
    assert path.read_bytes() == original
    assert file_patch(guard, args) == {**expected, "ok": True, "totalLines": 2, "replacements": 1}
    with pytest.raises(ToolError, match=f"FILE_CONTENT_CHANGED.*currentSha256={after}"):
        file_patch(guard, args)
    assert path.read_bytes() == b"one\r\nthree"


def test_concurrent_create_from_preview(tmp_path):
    guard = PathGuard(tmp_path)
    args = {"path": "new.v", "content": "module top; endmodule"}
    preview = file_patch(guard, {**args, "dryRun": True})
    assert preview["baseSha256"] == hashlib.sha256(b"").hexdigest()
    assert not (tmp_path / "new.v").exists()

    def apply():
        return file_patch(guard, {**args, "baseSha256": preview["baseSha256"]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(apply) for _ in range(2)]
    assert sum(f.exception() is None for f in futures) == 1
    assert any("FILE_CONTENT_CHANGED" in str(f.exception()) for f in futures)


def test_read_only_registry_reports_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(lint, "discover", lambda _: "/bin/slang")
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("slang", 15)))
    _, registry = _discover(_parser().parse_args(["--project", str(tmp_path)]))
    assert registry is not None
    response = registry.call(
        "ecc_fastcheck",
        {
            "engines": ["slang"],
            "overrides": [{"path": "new.sv", "content": "module top; endmodule"}],
        },
    )
    assert response["isError"] is False
    content = response["content"]
    assert isinstance(content, list)
    result = json.loads(content[0]["text"])
    assert not result["passed"] and result["errorCount"] == 1
    assert result["engines"][0]["exitCode"] is None
    assert "timed out" in result["diagnostics"][0]["message"]
    assert list(tmp_path.iterdir()) == []


def test_external_edit_while_patch_is_staged(tmp_path, monkeypatch):
    from ecc_agent.tools import local_files

    path = tmp_path / "top.v"
    path.write_text("original")
    create_temp = local_files.tempfile.mkstemp

    def external_edit(**kwargs):
        path.write_text("external")
        return create_temp(**kwargs)

    monkeypatch.setattr(local_files.tempfile, "mkstemp", external_edit)
    args = {
        "path": "top.v",
        "content": "replacement",
        "baseSha256": hashlib.sha256(b"original").hexdigest(),
    }
    with pytest.raises(ToolError, match="FILE_CONTENT_CHANGED"):
        file_patch(PathGuard(tmp_path), args)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text() == "external"
