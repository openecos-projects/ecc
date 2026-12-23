"""Exercise worker generation staging and readback without invoking a native tool."""

import json
import os

import pytest

from chipcompiler.analysis.quality.parameters.consumption import RECEIPT, observed_parameters
from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.engine.step import process
from chipcompiler.engine.step.worker import parameter_receipt
from test.engine.test_step_worker_handler import (
    _FakeFlow,
    _patch_worker_dependencies,
    _payload_stream,
    _workspace,
    _workspace_step,
)

_KEY = "route.RT.-thread_number"


def _native_output() -> bytes:
    rows = [
        "RT_CONFIG_INPUT",
        "  temp_directory_path",
        "    /private/untrusted",
        "  thread_number",
        "    6",
        "RT_CONFIG_BUILD",
    ]
    return b"".join(
        f"[RT stamp id DataManager.cpp:{line} \x1b[1;34mInfo\x1b[0m printConfig] {text}\n".encode()
        for line, text in enumerate(rows)
    )


@pytest.mark.parametrize("case", ["observed", "old_log", "ambiguous", "write_failure", "no_params"])
def test_worker_stages_only_current_observations(monkeypatch, tmp_path, case):
    step = _workspace_step(tmp_path, "routing", "ecc")
    log = step.directory / "log" / "routing.log"
    log.parent.mkdir(parents=True)
    step.log.file = log
    log.write_bytes(_native_output())  # An earlier run already used the same value.
    workspace = _workspace(tmp_path)
    flow = _FakeFlow(workspace)

    def run_tool(**_):
        if case != "old_log":
            os.write(1, _native_output())
        if case == "ambiguous":
            os.write(1, _native_output())
        return True

    def record_inputs(_workspace, _step, folder):
        doc = {
            "step": "routing",
            "tool": "ecc",
            "parameters": [{"param": _KEY, "value": "6"}],
            "config": {"routing": {"RT.-thread_number": "6"}},
        }
        (folder / "params.json").write_text(json.dumps(doc))
        return case != "no_params"

    def fail_receipt(*_args, **_kwargs):
        raise OSError("optional output unavailable")

    _patch_worker_dependencies(monkeypatch, tmp_path, step, flow, run_tool)
    monkeypatch.setattr(process, "write_step_parameter_evidence", record_inputs)
    monkeypatch.setattr(process, "missing_design_data", lambda *_, **__: frozenset())
    if case == "write_failure":
        monkeypatch.setattr(parameter_receipt, "write_staged_bytes_nofollow", fail_receipt)
    payload = json.load(
        _payload_stream(tmp_path, step, tmp_path / "result.json", layout_image=False)
    )
    result = {"events": []}
    assert process.run_step_worker(
        payload, result, lambda: None, flow_factory=lambda _: flow, tool_runner=run_tool
    )
    assert result["committed"]
    head = json.loads((step.directory / ".generations/head.json").read_bytes())
    generation = step.directory / ".generations" / head["active_generation_id"]
    evidence = generation / RECEIPT
    assert evidence.exists() == (case == "observed")
    if not evidence.exists():
        return
    receipt = evidence.read_bytes()
    assert len(receipt) < 512 and b"/private" not in receipt
    assert json.loads(receipt)["keys"] == [_KEY]
    row = {
        "name": step.name,
        "tool": step.tool,
        "directory": step.directory.name,
        "state": "Success",
        "active_generation_id": head["active_generation_id"],
        "manifest_sha256": head["manifest_sha256"],
    }
    (step.directory / "state.json").write_text(json.dumps({"step": step.name, **row}))
    (tmp_path / "home/flow.json").write_text(json.dumps({"steps": [row]}))
    ws = Workspace(tmp_path, tmp_path.name, {}, {}, project_params={})
    assert observed_parameters(ws) == {_KEY: "6"}
    assert ws.unchanged()
