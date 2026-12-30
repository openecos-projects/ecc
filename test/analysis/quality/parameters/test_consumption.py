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
from chipcompiler.data.workspace.layout import EccStep, StepInput
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.engine.step.worker.hold_evidence import stage_placeopt_evidence
from chipcompiler.tools.ecc_placeopt.artifacts import _records
from chipcompiler.tools.ecc_placeopt.config import (
    write_effective_config,
    write_parameter_consumption,
    write_step_config,
)
from chipcompiler.tools.ecc_placeopt.modes import build_invocation_plan
from chipcompiler.tools.ecc_placeopt.scenarios import ScenarioInputs
from chipcompiler.tools.ecc_placeopt.telemetry import PlaceOptTelemetry
from chipcompiler.tools.ecc_placeopt.utility import PlaceOptCapabilities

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


def _commit_irt(ws, issue=""):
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
    files = [] if issue == "unlisted" else [entry] * (2 if issue == "repeated" else 1)
    _publish(ws, folder, attempt, files)
    if issue == "request":
        (folder / "req.json").write_text(json.dumps({**old, "attempt_id": "different"}))
    if issue == "params":
        params.write_bytes(params.read_bytes() + b" ")


def _publish(ws, folder, attempt, files):
    parent = folder / ".generations" / attempt
    step = json.loads((folder / "req.json").read_bytes())["step"]
    manifest = {
        "schema_version": 1,
        "step_id": step,
        "attempt_id": attempt,
        "files": files,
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
    record = next(row for row in flow["steps"] if row["name"] == step)
    record["manifest_sha256"] = digest
    plan.write_text(json.dumps(flow))
    snapshot = ws.path / "home/engineering-snapshot.json"
    snapshot.write_text(json.dumps({**json.loads(snapshot.read_bytes()), "flow": flow}))


@pytest.mark.parametrize(
    ("name", "param", "flag", "field", "value"),
    [
        ("placement", "place.target_density", "--set", "target_density", 0.52),
        ("placement", "placeopt.phase2_engine", "--phase2-engine", "phase2_engine", "abc"),
        ("placement", "placeopt.phase2_max_cones", "--phase2-max-cones", "phase2_max_cones", 12),
        (
            "placement",
            "placeopt.enable_two_tier_hfn",
            "--enable-two-tier-hfn",
            "enable_two_tier_hfn",
            False,
        ),
        ("placement", "placeopt.cone_opt_windows", "--cone-opt-windows", "cone_opt_windows", 3),
        (
            "placement",
            "placeopt.cone_opt_area_budget",
            "--cone-opt-area-budget",
            "cone_opt_area_budget",
            0.05,
        ),
        ("cts", "timing_opt.hold_margin", "--hold-margin", "hold_margin_effective_ns", 0.09),
        ("routing", "timing_opt.hold_margin", "--hold-margin", "hold_margin_effective_ns", 0.09),
        ("routing", "placeopt.dr_mode", "--dr-mode", "dr_mode", "fresh"),
        (
            "routing",
            "placeopt.enable_wcl_setup_guard",
            "--post-gr-setup-lib",
            "enable_wcl_setup_guard",
            True,
        ),
        ("routing", "route.bottom_layer", "--min-route-layer", "gpugr_bottom_routing_layer", "M2"),
        ("routing", "route.top_layer", "--max-route-layer", "gpugr_top_routing_layer", "M7"),
    ],
)
@pytest.mark.parametrize("issue", [None, "stale", "mismatch", "unsealed"])
def test_placeopt_requires_matching_sealed_native_evidence(
    parameter_workspace, name, param, flag, field, value, issue
):
    key = "placement:place.target_density" if param == "place.target_density" else param
    ws = parameter_workspace(explicit={key: value})
    folder = ws.path / f"custom_{name}"
    step = EccStep(name=name, tool="placeopt", directory=folder)
    attempt = json.loads((folder / "req.json").read_bytes())["attempt_id"]
    parent = folder / ".generations" / attempt
    effective = write_effective_config(
        step,
        {
            "schema_version": 1,
            "attempt_id": attempt,
            "effective_params": {field: None if issue == "mismatch" else value},
            "hold_margin_requested_ns": 0.09,
            "hold_margin_effective_ns": 0.09,
        },
    )
    receipt = write_parameter_consumption(
        step,
        attempt_id="old" if issue == "stale" else attempt,
        params_sha256=hashlib.sha256((folder / "params.json").read_bytes()).hexdigest(),
        records=[{"param": param, "cli_flag": flag, "value": value}],
        source_version="1.2.3",
    )
    stage_placeopt_evidence(folder, parent, name, attempt)
    files = []
    for path in (effective, receipt):
        relative = path.relative_to(folder)
        if issue == "stale":
            assert not (parent / relative).exists()
            continue
        data = (parent / relative).read_bytes()
        if issue == "unsealed" and path == effective:
            continue
        files.append(
            {
                "relative_path": str(relative),
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    _publish(ws, folder, attempt, files)
    assert observed_parameters(ws) == ({} if issue else {key: value})
    row = next(row for row in analyze_parameters(ws)["records"] if row["key"] == key)
    # Density has a receipt but no audited native support in the public catalogue.
    expected = "unknown" if issue or param == "place.target_density" else "observed"
    assert row["support"]["consumption"] == expected
    assert row["support"]["improved"] is None
    assert ws.unchanged()


@pytest.mark.parametrize("margin", [None, 0.1])
def test_routing_records_only_native_hold_margin(parameter_workspace, margin):
    key = "timing_opt.hold_margin"
    ws = parameter_workspace(explicit={key: 0.1, "placeopt.dr_mode": "fresh"})
    folder = ws.path / "custom_routing"
    attempt = json.loads((folder / "req.json").read_bytes())["attempt_id"]
    step = EccStep(
        name="routing", tool="placeopt", directory=folder, input=StepInput(def_=folder / "in.def")
    )
    workspace = Workspace(directory=ws.path, config=workspace_config_paths(ws.path))
    workspace.config["optimization"].write_text(json.dumps({"placeopt": {"dr_mode": "fresh"}}))
    config = write_step_config(workspace, step)
    plan = build_invocation_plan(
        workspace,
        step,
        binary="ecc-placeopt",
        placement_config=config,
        optimization_config=config.with_name("optimization.json"),
        scenarios=ScenarioInputs(hold_margin_ns=0.1),
        capabilities=PlaceOptCapabilities(),
    )
    assert plan.effective_params["hold_margin_effective_ns"] is None
    _records(step, plan, PlaceOptTelemetry(hold_margin_effective_ns=margin), attempt, "1.2.3")
    effective = json.loads((folder / "analysis/effective-config.json").read_bytes())
    assert effective["hold_margin_requested_ns"] == 0.1
    assert (
        effective["hold_margin_effective_ns"]
        == effective["effective_params"]["hold_margin_effective_ns"]
        == margin
    )
    expected = {"placeopt.dr_mode": "fresh"}
    if margin is not None:
        expected[key] = margin
    receipt = json.loads((folder / RECEIPT).read_bytes())
    assert {row["param"]: row["value"] for row in receipt["records"]} == expected
    parent = folder / ".generations" / attempt
    stage_placeopt_evidence(folder, parent, step.name, attempt)
    files = []
    for path in (parent / "analysis").iterdir():
        raw = path.read_bytes()
        files.append(
            {
                "relative_path": str(path.relative_to(parent)),
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    _publish(ws, folder, attempt, files)
    assert observed_parameters(ws) == expected
    row = next(row for row in analyze_parameters(ws)["records"] if row["key"] == key)
    assert row["support"]["consumption"] == ("unknown" if margin is None else "observed")


def test_receipt_has_no_plain_values_or_paths_and_only_contains_matched_inputs(parameter_workspace):
    ws = parameter_workspace(extra_steps={"routing": "ecc"}, explicit={_KEY: "6"})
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
    ws = parameter_workspace(
        extra_steps={"routing": "ecc"}, explicit={_KEY: "6", "route.RT.-enable_timing": "1"}
    )
    _commit_irt(ws)
    assert observed_parameters(ws) == {_KEY: "6", _OPTION: "0"}
    rows = {row["key"]: row for row in analyze_parameters(ws)["records"]}
    for key in (_KEY, _OPTION):
        assert rows[key]["support"]["consumption"] == "observed"
        assert rows[key]["support"]["improved"] is None
    for key in ("route.RT.-enable_timing", "route.top_layer"):
        assert rows[key]["support"]["consumption"] == "unknown"
    assert ws.unchanged()


def test_new_workspace_value_cannot_inherit_a_previous_observation(parameter_workspace):
    ws = parameter_workspace(extra_steps={"routing": "ecc"}, explicit={_KEY: "6"})
    _commit_irt(ws)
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
    ws = parameter_workspace(extra_steps={"routing": "ecc"}, explicit={_KEY: "6"})
    _commit_irt(ws, issue)
    assert not observed_parameters(ws)
    row = next(row for row in analyze_parameters(ws)["records"] if row["key"] == _KEY)
    assert row["support"]["consumption"] == "unknown"
    assert row["support"]["improved"] is None
