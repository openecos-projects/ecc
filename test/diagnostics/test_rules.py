import json
import os
from pathlib import Path

import pytest

from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.diagnostics.origin import harden_export


def classify(root: Path, step: str, text: str, *, message: str | None = None, **kwargs):
    log = root / "tool.log"
    log.write_text(text)
    return step_failure(
        FailureKind.TOOL_ERROR,
        message or f"{step} reported failure",
        log_file=log,
        workspace_dir=root,
        step_dir=root,
        step_name=step,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("step", "text", "code", "restart"),
    [
        (
            "synthesis",
            "ERROR: Can't open include file 'soc_defs.vh'!",
            "synthesis.include_missing",
            "synthesis",
        ),
        (
            "synthesis",
            "ERROR: Cannot open Liberty file slow.lib",
            "synthesis.liberty_error",
            "synthesis",
        ),
        (
            "pre_floorplan",
            "ERROR: master SRAM_4K not found in LEF",
            "floorplan.macro_lef_missing",
            "pre_floorplan",
        ),
        (
            "pre_floorplan",
            "ERROR: core area exceeds die area",
            "floorplan.geometry_invalid",
            "pre_floorplan",
        ),
        (
            "macro_placement",
            "ERROR: macro sram0 outside core",
            "macro.placement_invalid",
            "macro_placement",
        ),
        (
            "macro_placement",
            "ERROR: Manual macro placement is required before post_floorplan.",
            "macro.manual_placement_required",
            "macro_placement",
        ),
        (
            "post_floorplan",
            "ERROR: unknown macro instance RAM1 in macro_location.tcl",
            "post_floorplan.macro_location_mismatch",
            "macro_placement",
        ),
        (
            "post_floorplan",
            "ERROR: PDN power layer MET6 not found",
            "post_floorplan.pdn_error",
            "post_floorplan",
        ),
        ("placement", "ERROR: cannot open slow.sdc", "placeopt.liberty_or_sdc_error", "placement"),
        ("cts", "ERROR: legalization stage failed", "placeopt.substage_failed", "cts"),
        ("routing", "ERROR: PlaceOpt FF hold repair failed", "placeopt.substage_failed", "routing"),
        (
            "placement",
            "ERROR: ecc-placeopt: unknown option --bad",
            "placeopt.cli_or_config_error",
            "placement",
        ),
        ("routing", "ERROR: [iECO-DR] repair failed", "placeopt.dr_failed", "routing"),
        (
            "cts",
            "ERROR: ecc-placeopt failed for step cts failure_reason=timeout",
            "placeopt.flow_failed",
            "cts",
        ),
        (
            "preplace",
            "ERROR: path contains whitespace: /tmp/my design",
            "sizer.whitespace_path",
            "placement",
        ),
        (
            "timing_optimization",
            "ERROR: cannot open slow.sdc",
            "sizer.liberty_or_sdc_error",
            "routing",
        ),
        (
            "timing_optimization",
            "ERROR: hold_opt stage failed",
            "sizer.substage_failed",
            "routing",
        ),
        (
            "timing_optimization",
            "[ERROR DPL-0038] Utilization greater than 100%, impossible to legalize",
            "placement.area_or_density_infeasible",
            "pre_floorplan",
        ),
        (
            "legalization",
            "[ERROR DPL-0038] Utilization greater than 100%, impossible to legalize",
            "placement.area_or_density_infeasible",
            "pre_floorplan",
        ),
        (
            "placement",
            "ERROR: insufficient placeable area after blockages",
            "placement.area_or_density_infeasible",
            "placement",
        ),
        (
            "legalization",
            "ERROR: overlap with fixed macro instance RAM1 (12, 13)",
            "legalization.overlap_or_fixed_conflict",
            "macro_placement",
        ),
        (
            "legalization",
            "ERROR: standard-cell overlap at instance U42 (2, 3)",
            "legalization.overlap_or_fixed_conflict",
            "placement",
        ),
        ("cts", "ERROR: clock port clk not found", "cts.clock_unbound_or_no_sinks", "cts"),
        ("cts", "ERROR: CTS buffer BUF_X8 not found", "cts.buffer_or_layer_invalid", "cts"),
        ("routing", "ERROR: via master V56 not found", "routing.layer_or_via_invalid", "routing"),
        (
            "routing",
            "ERROR: 3 unrouted nets on layer M4 (20, 33)",
            "routing.congestion_or_unrouted",
            "routing",
        ),
        ("filler", "ERROR: filler master FILL1 not found", "filler.master_or_gap_failed", "filler"),
        (
            "sta",
            "ERROR: STA SPEF does not exist for TYP/TYPICAL at 25C: top.spef",
            "sta.spef_missing",
            "rcx",
        ),
        ("sta", "ERROR: 125 unconstrained endpoints", "sta.unconstrained", "sta"),
        ("rcx", "ERROR: ITF process file slow.itf missing", "rcx.spef_or_tech_missing", "rcx"),
        (
            "rcx",
            "ERROR: Invalid capacitance geometry: etch creates overlapping adjacent wire geometry",
            "rcx.geometry_invalid",
            "rcx",
        ),
    ],
)
def test_terminal_evidence(tmp_path, step, text, code, restart):
    failure = classify(tmp_path, step, text)
    assert (failure.get("code"), failure.get("recovery_start_step")) == (code, restart)
    action = failure.get("actions", [])[0]
    assert (
        action.get("id")
        and action.get("label_key")
        and action.get("label_fallback")
        and action.get("cli_command") is None
        and failure.get("confidence") == "confirmed"
    )
    if step == "placement" and code == "placement.area_or_density_infeasible":
        assert action.get("prefer_fork")
    if code == "placeopt.substage_failed":
        assert failure.get("facts", {}).get("substage") == (
            "legalization" if step == "cts" else "hold_opt"
        )
    if step == "legalization" and code == "legalization.overlap_or_fixed_conflict":
        assert {"instance", "x", "y"} <= failure.get("facts", {}).keys()
    if code == "placement.area_or_density_infeasible" and restart == "pre_floorplan":
        # A terminal capacity failure identifies the stage. Its text supplies
        # neither the current target nor evidence that the outline can change.
        assert action.get("id") == "inspect_inputs" and not action.get("prefer_fork")
        assert "suggestedCoreUtil" not in failure.get("facts", {})
    if code == "macro.manual_placement_required":
        assert failure.get("kind") == FailureKind.GATE_BLOCKED.value
        assert action.get("id") == "open_macro_editor"
    if step == "routing" and code.endswith("unrouted"):
        assert failure.get("facts", {}) | {"evidence": ""} == {
            "unrouted_nets": 3,
            "layer": "M4",
            "x": 20,
            "y": 33,
            "evidence": "",
        }


@pytest.mark.parametrize("step", ["drc", "lvs"])
def test_checker_report_vs_missing_stale_and_crash(tmp_path, step):
    missing = classify(tmp_path, step, f"ERROR: {step} report missing after tool exit")
    assert missing.get("code") == f"{step}.report_missing"
    feature = tmp_path / "feature" / f"{step}.step.json"
    feature.parent.mkdir()
    location = (
        {"rule": "spacing", "layer": "M2", "x": 100, "y": 120} if step == "drc" else {"net": "clk"}
    )
    feature.write_text(
        json.dumps({"number" if step == "drc" else "violation_count": 3, "violations": [location]})
    )
    failure = classify(tmp_path, step, "")
    assert failure.get("code") == f"{step}.violations_detected"
    assert failure.get("facts", {}) == {"count": 3, **location}
    assert failure.get("actions", [])[0]["tier"] == "decision"
    assert classify(tmp_path, step, "Segmentation fault").get("code") == f"{step}.tool_crash"
    os.utime(feature, (10, 10))
    assert classify(tmp_path, step, "", started_at=20).get("code") == f"{step}.report_stale"


def test_timing_scenario_and_clockless(tmp_path):
    (tmp_path / "analysis").mkdir()
    (tmp_path / "analysis/qor_metrics.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "step": "sta",
                "metrics": [{"id": "sta_hold_wns", "value": -0.12, "corner": "FAST/-40"}],
            }
        )
    )
    violation = classify(tmp_path, "sta", "")
    assert violation.get("facts", {}) == {
        "analysis": "hold",
        "slack": -0.12,
        "scenario": "FAST/-40",
    }
    assert violation.get("code") == "sta.timing_violation"
    assert violation.get("actions", [])[0].get("id") == "sta.timing_violation"
    assert "code" not in classify(tmp_path, "cts", "ERROR: 0 clock sinks", no_clock=True)


@pytest.mark.parametrize("stage", ["gds_merge", "abstract_lef", "timing_lib"])
def test_harden_origin(stage):
    with pytest.raises(StepDiagnosticError) as caught, harden_export(stage, "top.out"):
        raise RuntimeError("native writer failed")
    assert (caught.value.error.code, caught.value.error.substage) == ("harden.export_failed", stage)


def test_native_marker_and_sta_gate(tmp_path):
    drc = tmp_path / "data/drc"
    drc.mkdir(parents=True)
    (drc / "violation_map.json").write_text(
        json.dumps([{"type": "Short", "shape": [6, 8, 15, 21, "MET2"]}])
    )
    assert classify(tmp_path, "drc", "").get("facts") == {
        "count": 1,
        "rule": "Short",
        "layer": "MET2",
        "x": 6,
        "y": 8,
    }
    (tmp_path / "checklist.json").write_text(
        json.dumps(
            {
                "checklist": [
                    {
                        "id": "quality.sta.setup_closed",
                        "owner": "qor",
                        "state": "failed",
                        "step": "sta",
                        "blocked": True,
                        "summary": "sta_setup_wns=-0.27 (required >= 0)",
                    }
                ]
            }
        )
    )
    assert classify(tmp_path, "sta", "").get("code") == "sta.timing_violation"


def test_worker_message_utilization_overflow_and_manual_macro_gate(tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "home/params.toml").write_text("[params.core]\nutilitization = 0.78\n")
    overflow = classify(
        tmp_path,
        "timing_optimization",
        "[INFO] step finished with error",
        message=(
            "timing_optimization(sizer) worker reported failure: "
            "RuntimeError: utilization 103.44% is larger than the 99.00% limit. "
            "Please change the core size."
        ),
    )
    assert overflow.get("code") == "placement.area_or_density_infeasible"
    assert overflow.get("recovery_start_step") == "pre_floorplan"
    assert overflow.get("facts", {}).get("utilization_pct") == 103.44
    assert overflow.get("facts", {}).get("limit_pct") == 99.0
    assert overflow.get("actions", [])[0].get("params") == {"from_step": "pre_floorplan"}
    macro_gate = classify(
        tmp_path,
        "macro_placement",
        "",
        message=(
            "macro_placement(ecc) worker reported failure: Manual macro placement is required."
        ),
    )
    assert macro_gate.get("code") == "macro.manual_placement_required"
    assert macro_gate.get("kind") == FailureKind.GATE_BLOCKED.value
    assert macro_gate.get("actions", [])[0]["id"] == "open_macro_editor"
