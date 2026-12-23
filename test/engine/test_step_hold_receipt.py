"""Successful Hold passes must agree and must be scoped to the current attempt."""

import json
import os
import time

import pytest

from chipcompiler.analysis.quality.parameters.consumption import RECEIPT, observed_parameters
from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.data.config_params import sizer_native
from chipcompiler.engine.step import process
from chipcompiler.engine.step.worker.hold_evidence import _inputs
from chipcompiler.runtime.spi.tool import StepReport
from chipcompiler.storage.generation.store import GenerationStore
from test.engine.test_step_worker_handler import (
    _FakeFlow,
    _patch_worker_dependencies,
    _payload_stream,
    _workspace,
    _workspace_step,
)

_MARGIN = "timing_opt.hold_margin"
_MODE = "timing_opt.hold_rc_mode"


def _output(margin="0.07", mode="global_routing"):
    return (
        f"Parasitics mode: {mode}\n"
        "----------- Report Options -----------\n"
        f"Hold margin    : {margin} ns\n"
        "--------- Design Information ---------\n"
    ).encode()


def test_parse_native_hold_report():
    assert _inputs(_output("7e-2", "placement")) == {"hold_margin": 0.07, "rc_mode": "placement"}
    assert _inputs(_output("0", "postroute_spef (fallback: global_routing)")) == {"hold_margin": 0}
    assert _inputs(_output() + _output()) == {}
    assert _inputs(b"Hold margin    : 0.07 ns\n") == {}
    for bad in ["NaN", "1e500", "-1", "0.07 ps", "0.07 ns\nHold margin    : 0.07"]:
        assert "hold_margin" not in _inputs(_output(bad))


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("", {_MARGIN: 0.07, _MODE: "global_routing"}),
        ("second_margin", {_MODE: "global_routing"}),
        ("fallback", {_MARGIN: 0.07}),
        ("stale_stdout", {}),
        ("wrong_attempt", {}),
        ("missing_hold", {}),
        ("wrong_pass", {}),
        ("no_logs", {}),
        ("link", {}),
        ("hardlink", {}),
        ("duplicate", {}),
        ("wrong_params", {_MODE: "global_routing"}),
        ("modified_params", {}),
        ("modified_receipt", {}),
    ],
)
def test_worker_seals_only_this_attempts_hold_options(monkeypatch, tmp_path, fault, expected):
    step = _workspace_step(tmp_path, "timing_optimization", "sizer")
    folder = step.directory
    log = folder / "log" / "timing_optimization.log"
    log.parent.mkdir(parents=True)
    step.log.file = log
    log.write_bytes(_output())  # Never use the aggregate log for Hold.
    flow = _FakeFlow(_workspace(tmp_path))
    store = GenerationStore(folder, step.name)

    def run_tool(**_):
        attempt = os.environ["ECOS_ATTEMPT_ID"]
        terms = []
        for phase, name in [("setup", "start"), ("hold", "first"), ("hold", "second")]:
            result = {
                "schema_version": 1,
                "tool_id": step.tool,
                "attempt_id": attempt,
                "invocation_id": name,
                "pass_id": phase,
                "status": "ok",
            }
            terms.append(
                {
                    "attempt_id": attempt,
                    "invocation_id": name,
                    "raw_returncode": 0,
                    "signal_number": None,
                    "timed_out": False,
                    "tool_id": step.tool,
                    "tool_result_status": "ok",
                }
            )
            stdout = log.parent / name / "stdout.log"
            stdout.parent.mkdir()
            stdout.write_bytes(_output("0.02" if phase == "setup" else "0.07"))
            if name == "second":
                if fault == "second_margin":
                    stdout.write_bytes(_output("0.03"))
                if fault == "fallback":
                    stdout.write_bytes(_output(mode="postroute_spef (fallback: global_routing)"))
                if fault == "stale_stdout":
                    os.utime(stdout, (1, 1))
                if fault == "wrong_attempt":
                    result["attempt_id"] = "other"
                if fault == "wrong_pass":
                    result["pass_id"] = "setup"
                if fault == "missing_hold":
                    continue
                if fault == "no_logs":
                    stdout.unlink()
                if fault in ("link", "hardlink"):
                    original = stdout.rename(tmp_path / "external")
                    if fault == "link":
                        stdout.symlink_to(original)
                    else:
                        stdout.hardlink_to(original)
                if fault == "duplicate":
                    stdout.write_bytes(_output() * 2)
            store.tool_result_path(attempt, phase, name).write_text(json.dumps(result))
        return StepReport(step.name, attempt, step.tool, "ok", child_terminations=tuple(terms))

    def record_inputs(_workspace, _step, directory):
        doc = {
            "step": step.name,
            "tool": step.tool,
            "parameters": [
                {"param": _MARGIN, "value": 0.07},
                {"param": _MODE, "value": "global_routing"},
            ],
            "config": {
                "sizer": {
                    "hold_stage.hold_margin": 0.08 if fault == "wrong_params" else 0.07,
                    "hold_stage.rc_mode": "global_routing",
                }
            },
        }
        (directory / "params.json").write_text(json.dumps(doc))
        return True

    _patch_worker_dependencies(monkeypatch, tmp_path, step, flow, run_tool)
    monkeypatch.setattr(process, "write_step_parameter_evidence", record_inputs)
    monkeypatch.setattr(process, "missing_design_data", lambda *_, **__: frozenset())
    payload = json.load(
        _payload_stream(tmp_path, step, tmp_path / "result.json", layout_image=False)
    )
    # File timestamps can have a lower resolution than time.time_ns.
    started_ns = time.time_ns() - 1_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: started_ns)
    result = {"events": []}
    assert process.run_step_worker(
        payload, result, lambda: None, flow_factory=lambda _: flow, tool_runner=run_tool
    )
    assert result["committed"]
    head = json.loads((folder / ".generations/head.json").read_bytes())
    receipt = folder / ".generations" / head["active_generation_id"] / RECEIPT
    if fault == "modified_params":
        with (folder / "params.json").open("ab") as f:
            f.write(b" ")
    if fault == "modified_receipt":
        receipt.chmod(0o600)
        receipt.write_bytes(receipt.read_bytes() + b" ")
    if expected:
        data = json.loads(receipt.read_bytes())
        assert data["keys"] == sorted(expected)
        assert data["source_version"] == sizer_native.SOURCE_VERSION
        assert data["source"] == "sizer.ReportOptions.hold"
        assert len(receipt.read_bytes()) < 512
    row = {
        "name": step.name,
        "tool": step.tool,
        "state": "Success",
        "directory": folder.name,
        "active_generation_id": head["active_generation_id"],
        "manifest_sha256": head["manifest_sha256"],
    }
    (folder / "state.json").write_text(json.dumps({"step": step.name, **row}))
    (tmp_path / "home/flow.json").write_text(json.dumps({"steps": [row]}))
    ws = Workspace(tmp_path, tmp_path.name, {}, {}, project_params={})
    assert observed_parameters(ws) == expected and ws.unchanged()
