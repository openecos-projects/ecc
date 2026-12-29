import json

import pytest

from chipcompiler.analysis.diagnostics.utilization import overflow_cause
from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.data.workspace.paths import workspace_config_paths


@pytest.mark.parametrize(
    ("kind", "code", "message", "measured"),
    [
        (
            "tool_error",
            "step.tool_error",
            "timing_optimization(sizer) worker reported failure: RuntimeError: utilization "
            "103.04% is larger than the 99.00% limit. Please change the core size.",
            103.04,
        ),
        (
            "input_error",
            "placement.area_or_density_infeasible",
            "Cell area exceeded core capacity (103.44% > 99.00% limit).",
            103.44,
        ),
    ],
)
def test_replay_overflow(project, set_flow, inspect_project, kind, code, message, measured):
    workspace = project / "source"
    baseline = "[params]\nclock_period = 2.5\n[params.core]\nutilitization = 0.70\n"
    (workspace / "home/params.toml").write_text(baseline)
    failure = {"kind": kind, "code": code, "message": message, "summary": message}
    if kind == "input_error":
        failure["facts"] = {"utilization_pct": measured, "limit_pct": 99.0}
    set_flow(["pre_floorplan"])
    flow_path = workspace / "home/flow.json"
    flow_doc = json.loads(flow_path.read_text())
    flow_doc["steps"].append(
        {
            "name": "timing_optimization",
            "tool": "sizer",
            "directory": "timing_optimization_sizer",
            "state": "Incomplete",
            "failure": failure,
        }
    )
    flow_path.write_text(json.dumps(flow_doc))
    _, report = inspect_project("diagnose", "--workspace", "source")
    root = report["root_cause"]
    live = step_failure(
        FailureKind(kind),
        message,
        log_file=None,
        workspace_dir=workspace,
        step_name="timing_optimization",
        structured_error=failure,
    )
    assert live["kind"] == report["flow"]["failures"][0]["failure_kind"] == "input_error"
    assert live.get("code") == root["code"] == "placement.area_or_density_infeasible"
    assert live.get("facts") == root["facts"]
    assert (
        root["facts"].items()
        >= {
            "classification": "UTILIZATION_OVERFLOW",
            "measuredUtilizationPct": measured,
            "limitPct": 99,
            "currentCoreUtil": 0.7,
            "suggestedCoreUtil": 0.65,
            "estimatedCoreAreaExpansionRatio": 1.0769,
        }.items()
    )
    assert "fixed-frame" in live.get("hint", "") and "clock period unchanged" in live.get(
        "hint", ""
    )
    assert root["actions"][0]["allowed_knobs"] == ["floorplan.core_util"]
    assert root["actions"][0]["params"] == {"from_step": "pre_floorplan"}
    assert (workspace / "home/params.toml").read_text() == baseline


@pytest.mark.parametrize(
    "mode,current,size,expected",
    [
        ("die_util", 0.50, [], 0.45),
        ("die_util", 0.45, [], 0.40),
        ("die_util", 0.44, [], None),
        ("die_util", 0.40, [], None),
        ("die_util", 0.20, [], None),
        ("die_size", 0.50, [], None),
        ("die_util", 0.50, [100, 200], None),
        (None, 0.50, [], None),
    ],
)
def test_prior_suggestion_requires_a_mutable_outline_and_a_full_step(
    tmp_path, mode, current, size, expected
):
    (tmp_path / "home").mkdir()
    (tmp_path / "home/params.toml").write_text(
        f"[params.core]\nutilitization = {current}\n[params.die]\nsize = {size}\n"
    )
    if mode:
        path = workspace_config_paths(tmp_path)["floorplan"]
        path.parent.mkdir()
        path.write_text(json.dumps({"die_builder": {"mode": mode}}))
    old = {
        "classification": "UTILIZATION_OVERFLOW",
        "measuredUtilizationPct": 102.0,
        "limitPct": 99.0,
        "currentCoreUtil": 0.75,
        "suggestedCoreUtil": 0.15,
        "estimatedCoreAreaExpansionRatio": 5,
    }
    cause = overflow_cause(
        "timing_optimization", "", tmp_path, code="placement.area_or_density_infeasible", prior=old
    )
    assert cause and cause.facts and cause.actions
    assert cause.facts["currentCoreUtil"] == current
    assert cause.facts.get("suggestedCoreUtil") == expected
    assert old["suggestedCoreUtil"] == 0.15
    if expected is not None:
        assert cause.facts["estimatedCoreAreaExpansionRatio"] == round(current / expected, 4)
        assert cause.actions[0]["id"] == "fork_candidate"
    else:
        assert "estimatedCoreAreaExpansionRatio" not in cause.facts
        assert "floorplan.core_util=" not in cause.hint
        assert "allowed_knobs" not in cause.actions[0]
        assert cause.actions[0]["id"] == "inspect_inputs"


def test_capacity_only_never_raises_low_utilization(tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "home/params.toml").write_text("[params.floorplan]\ncore_util = 0.32\n")
    result = step_failure(
        FailureKind.TOOL_ERROR,
        "Sizer: area exceeds available core capacity",
        log_file=None,
        workspace_dir=tmp_path,
        step_name="preplace",
    )
    assert result.get("facts", {})["currentCoreUtil"] == 0.32
    assert result.get("facts", {})["measuredUtilizationPct"] is None
    assert "suggestedCoreUtil" not in result.get("facts", {})


def test_confirmed_sizer_domain_code_keeps_measurement(tmp_path):
    log = tmp_path / "sizer.log"
    log.write_text("[ERROR] Sizer: utilization 103.04% is larger than the 99.00% limit.\n")
    failure = step_failure(
        FailureKind.TOOL_ERROR,
        "Sizer failed for step timing_optimization",
        log_file=log,
        workspace_dir=tmp_path,
        step_name="timing_optimization",
        resource_observation={
            "arbitration": {
                "primary_code": "placement.area_or_density_infeasible",
                "confidence": "confirmed",
            }
        },
    )
    assert failure["kind"] == "input_error"
    assert failure.get("facts", {}).get("measuredUtilizationPct") == 103.04
