"""Only consistent PlaceOpt evidence from the committed attempt proves hold settings."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.parameters.consumption import RECEIPT, observed_parameters
from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.data.types import ToolName
from chipcompiler.engine.step import process
from chipcompiler.runtime.spi.tool import StepReport
from chipcompiler.tools.ecc_placeopt import config
from test.engine.test_step_worker_handler import (
    _FakeFlow,
    _patch_worker_dependencies,
    _payload_stream,
    _workspace,
    _workspace_step,
)

_MARGIN = "timing_opt.hold_margin"
_EFFECTIVE = Path("analysis/effective-config.json")


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "missing_effective",
        "missing_receipt",
        "foreign_effective",
        "foreign_receipt",
        "wrong_digest",
        "wrong_step",
        "wrong_tool",
        "wrong_source",
        "invalid_records",
        "link",
        "hardlink",
        "clamped",
        "duplicate",
        "modified_params",
        "modified_effective",
        "modified_receipt",
    ],
)
def test_worker_seals_only_this_attempts_placeopt_evidence(monkeypatch, tmp_path, fault):
    step = _workspace_step(tmp_path, "routing", ToolName.PLACEOPT)
    folder = step.directory
    flow = _FakeFlow(_workspace(tmp_path))
    params = folder / "params.json"

    def record_inputs(_workspace, _step, directory):
        doc = {
            "step": step.name,
            "tool": step.tool,
            "parameters": [{"param": _MARGIN, "value": 0.07}],
            "config": {"optimization": {"hold_stage.hold_margin": 0.07}},
        }
        (directory / "params.json").write_text(json.dumps(doc))
        return True

    def run_tool(**_):
        attempt = os.environ["ECOS_ATTEMPT_ID"]
        digest = hashlib.sha256(params.read_bytes()).hexdigest()
        margin = 0.03 if fault == "clamped" else 0.07
        effective = config.write_effective_config(
            step,
            {
                "schema_version": 1,
                "attempt_id": "other" if fault == "foreign_effective" else attempt,
                "hold_margin_requested_ns": 0.07,
                "hold_margin_effective_ns": margin,
                "effective_params": {"hold_margin_effective_ns": margin},
            },
        )
        record = {"param": _MARGIN, "value": margin, "cli_flag": "--hold-margin"}
        receipt = config.write_parameter_consumption(
            step,
            attempt_id="other" if fault == "foreign_receipt" else attempt,
            params_sha256="0" * 64 if fault == "wrong_digest" else digest,
            source_version="1.2.3",
            records=[record, record] if fault == "duplicate" else [record],
        )
        changes = {
            "wrong_step": {"step": "cts"},
            "wrong_tool": {"tool": "ecc"},
            "wrong_source": {"source": "irt.printConfig"},
            "invalid_records": {"records": {}},
        }
        if fault in changes:
            receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), **changes[fault]}))
        if fault == "missing_effective":
            effective.unlink()
        if fault == "missing_receipt":
            receipt.unlink()
        if fault in ("link", "hardlink"):
            original = receipt.rename(tmp_path / "external")
            if fault == "link":
                receipt.symlink_to(original)
            else:
                receipt.hardlink_to(original)
        return StepReport(step.name, attempt, step.tool, "ok")

    _patch_worker_dependencies(monkeypatch, tmp_path, step, flow, run_tool)
    monkeypatch.setattr(config, "write_step_config", lambda *_: None)
    monkeypatch.setattr(process, "write_step_parameter_evidence", record_inputs)
    monkeypatch.setattr(process, "missing_design_data", lambda *_, **__: frozenset())
    payload = json.load(
        _payload_stream(tmp_path, step, tmp_path / "result.json", layout_image=False)
    )
    result = {"events": []}
    assert process.run_step_worker(
        payload, result, lambda: None, flow_factory=lambda _: flow, tool_runner=run_tool
    ), result
    assert result["committed"]
    head = json.loads((folder / ".generations/head.json").read_bytes())
    generation = folder / ".generations" / head["active_generation_id"]
    staged = fault in ("none", "hardlink", "clamped", "duplicate") or fault.startswith("modified_")
    for path in (_EFFECTIVE, RECEIPT):
        if staged:
            assert (generation / path).read_bytes() == (folder / path).read_bytes()
        else:
            assert not (generation / path).exists()
    if fault == "hardlink":
        (tmp_path / "external").write_bytes(b"changed after commit")
    targets = {
        "modified_params": params,
        "modified_effective": generation / _EFFECTIVE,
        "modified_receipt": generation / RECEIPT,
    }
    if fault in targets:
        target = targets[fault]
        target.chmod(0o600)
        target.write_bytes(target.read_bytes() + b" ")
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
    assert observed_parameters(ws) == ({_MARGIN: 0.07} if fault in ("none", "hardlink") else {})
    assert ws.unchanged()
