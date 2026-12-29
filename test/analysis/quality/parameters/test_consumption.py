"""A printed, configured, committed value is evidence of adoption, not improvement."""

import hashlib
import json

import pytest

from chipcompiler.analysis.quality.parameters import analyze_parameters
from chipcompiler.analysis.quality.parameters.consumption import (
    RECEIPT,
    build_receipt,
    observed_parameters,
)
from chipcompiler.data.workspace.paths import workspace_config_paths

_KEY = "route.RT.-thread_number"
_OPTION = "route.RT.-output_inter_result"


def _output(*fields: tuple[str, str]) -> bytes:
    lines = ["RT_CONFIG_INPUT"]
    for name, value in fields:
        lines.extend([f"  {name}", f"    {value}"])
    lines.append("RT_CONFIG_BUILD")
    return b"".join(
        f"[RT today tag DataManager.cpp:{i} Info printConfig] {line}\n".encode()
        for i, line in enumerate(lines)
    )


def _commit(ws, issue=""):
    """Prepare a synthetic fixture with independently verifiable generation metadata."""
    folder = ws.path / "custom_routing"
    old = json.loads((folder / "req.json").read_bytes())
    attempt = old["attempt_id"]
    parent = folder / ".generations" / attempt
    params = folder / "params.json"
    receipt = build_receipt(
        "previous" if issue == "attempt" else attempt,
        params.read_bytes(),
        _output(("thread_number", "6"), ("output_inter_result", "0"), ("enable_timing", "1")),
    )
    assert receipt is not None
    if issue == "version":
        receipt = receipt.replace(b'"schema_version":1', b'"schema_version":2')
    if issue == "native":
        receipt = receipt.replace(b'"source_version":"', b'"source_version":"other')
    if issue == "duplicate":
        receipt = receipt.replace(b'"keys":[', b'"keys":["route.RT.-thread_number",')
    target = parent / RECEIPT
    target.parent.mkdir()
    if issue == "symlink":
        copy = ws.path / "outside"
        copy.write_bytes(receipt)
        target.symlink_to(copy)
    else:
        target.write_bytes(receipt + (b" " if issue == "modified" else b""))
    entry = {
        "relative_path": str(RECEIPT),
        "size_bytes": len(receipt),
        "sha256": hashlib.sha256(receipt).hexdigest(),
    }
    if issue == "checksum":
        entry["sha256"] = "0" * 64
    manifest = {
        "schema_version": 1,
        "step_id": "routing",
        "attempt_id": attempt,
        "files": [] if issue == "unlisted" else [entry] * (2 if issue == "repeated" else 1),
    }
    raw = json.dumps(manifest).encode()
    (parent / "artifact-manifest.v1.json").write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    for path in (folder / ".generations/head.json", folder / "state.json"):
        record = json.loads(path.read_bytes())
        record["manifest_sha256"] = digest
        path.write_text(json.dumps(record))
    plan = ws.path / "home/flow.json"
    flow = json.loads(plan.read_bytes())
    route = next(row for row in flow["steps"] if row["name"] == "routing")
    route["manifest_sha256"] = digest
    plan.write_text(json.dumps(flow))
    snapshot = ws.path / "home/engineering-snapshot.json"
    snapshot.write_text(json.dumps({**json.loads(snapshot.read_bytes()), "flow": flow}))
    if issue == "request":
        (folder / "req.json").write_text(json.dumps({**old, "attempt_id": "different"}))
    if issue == "params":
        params.write_bytes(params.read_bytes() + b" ")


def test_receipt_has_no_plain_values_or_paths_and_only_contains_matched_inputs(parameter_workspace):
    ws = parameter_workspace(explicit={_KEY: "6"})
    params = (ws.path / "custom_routing/params.json").read_bytes()
    output = _output(
        ("thread_number", "6"),
        ("temp_directory_path", "/private/token"),
        ("output_inter_result", "1"),
        ("enable_timing", "0"),
    )
    value = build_receipt("sample", params, output)
    assert value is not None and b"/private" not in value
    assert json.loads(value)["keys"] == [_KEY]
    for invalid in (
        output + output,
        _output(("thread_number", "6"), ("thread_number", "6")),
        output.replace(b"RT_CONFIG_BUILD", b"incomplete"),
        output.replace(b"DataManager.cpp", b"AnotherTool.cpp"),
        output.replace(b"    6", b"    7"),
        b"",
    ):
        assert build_receipt("sample", params, invalid) is None


def test_measurement_is_per_parameter_and_does_not_claim_better_ppa(parameter_workspace):
    ws = parameter_workspace(explicit={_KEY: "6", "route.RT.-enable_timing": "1"})
    _commit(ws)
    assert observed_parameters(ws) == {_KEY: "6", _OPTION: "0"}
    rows = {row["key"]: row for row in analyze_parameters(ws)["records"]}
    for key in (_KEY, _OPTION):
        assert rows[key]["support"]["consumption"] == "observed"
        assert rows[key]["support"]["improved"] is None
    for key in ("route.RT.-enable_timing", "route.top_layer"):
        assert rows[key]["support"]["consumption"] == "unknown"
    assert ws.unchanged()


def test_new_workspace_value_cannot_inherit_a_previous_observation(parameter_workspace):
    ws = parameter_workspace(explicit={_KEY: "6"})
    _commit(ws)
    path = workspace_config_paths(ws.path)["routing"]
    path.write_text(json.dumps({"RT": {"-thread_number": "9"}}))
    rows = {row["key"]: row for row in analyze_parameters(ws)["records"]}
    assert rows[_KEY]["status"] == "drift"
    assert rows[_KEY]["support"]["consumption"] == "unknown"
    assert rows[_OPTION]["support"]["consumption"] == "observed"


@pytest.mark.parametrize(
    "issue",
    [
        "attempt",
        "request",
        "params",
        "native",
        "version",
        "symlink",
        "checksum",
        "modified",
        "duplicate",
        "unlisted",
        "repeated",
    ],
)
def test_unverified_or_ambiguous_receipts_stay_unknown(parameter_workspace, issue):
    ws = parameter_workspace(explicit={_KEY: "6"})
    _commit(ws, issue)
    assert not observed_parameters(ws)
    row = next(row for row in analyze_parameters(ws)["records"] if row["key"] == _KEY)
    assert row["support"]["consumption"] == "unknown"
    assert row["support"]["improved"] is None
