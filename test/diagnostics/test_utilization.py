import pytest

from chipcompiler.data.step.failure import FailureKind, step_failure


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
    set_flow(
        ["pre_floorplan", "timing_optimization"],
        timing_optimization={"state": "Incomplete", "failure": failure},
    )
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
            "suggestedCoreUtil": 0.55,
            "estimatedCoreAreaExpansionRatio": 1.2727,
        }.items()
    )
    assert "fixed-frame" in live.get("hint", "") and "clock period unchanged" in live.get(
        "hint", ""
    )
    assert root["actions"][0]["allowed_knobs"] == ["floorplan.core_util"]
    assert root["actions"][0]["params"] == {"from_step": "pre_floorplan"}
    assert (workspace / "home/params.toml").read_text() == baseline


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
