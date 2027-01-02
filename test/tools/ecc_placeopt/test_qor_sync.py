"""End-to-end tests for PlaceOpt routing telemetry extraction and tool-aware QoR expectations."""

import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.analysis.qor.congestion import congestion_severity
from chipcompiler.analysis.qor.loader import MetricRecord, QorInputs
from chipcompiler.analysis.qor.trajectory import extract_stage_trajectory
from chipcompiler.analysis.qor.triage import verified_route_overflow
from chipcompiler.analysis.quality.measurements import measure
from chipcompiler.analysis.quality.reader import Workspace as QualityWorkspace
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum, ToolName
from chipcompiler.engine.signoff.collector import SignoffPackageCollector
from chipcompiler.engine.signoff.report import extract_design_report_data
from chipcompiler.tools.ecc import builder as ecc_builder
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc.measurements.expectations import (
    QOR_EXPECTED_METRICS_BY_STEP,
    expected_qor_metrics_for_step,
)
from chipcompiler.tools.ecc_placeopt import artifacts as placeopt_artifacts
from chipcompiler.tools.ecc_placeopt import metrics as placeopt_metrics
from chipcompiler.tools.ecc_placeopt.telemetry import parse_telemetry_file


def _write_db_summary(
    path: Path,
    *,
    clock_count: int = 12,
    clock_area: float = 28.5,
    wire_len: float | None = None,
    num_via: int | None = None,
) -> None:
    payload: dict[str, object] = {
        "Design Layout": {
            "die_area": 2500.0,
            "core_area": 1800.0,
            "die_bounding_width": 50.0,
            "die_bounding_height": 50.0,
            "die_usage": 0.40,
            "core_usage": 0.55,
            "std_cell_utilization": 0.52,
            "design_dbu": 1000,
        },
        "Design Statis": {
            "num_iopins": 40,
            "num_instances": 520,
            "num_nets": 480,
        },
        "Instances": {
            "total": {"num": 520, "area": 950.0},
            "logic": {"num": 500, "area": 900.0},
            "clock": {"num": clock_count, "area": clock_area},
            "macros": {"num": 0, "area": 0.0},
            "iopads": {"num": 0, "area": 0.0},
        },
    }
    if wire_len is not None and num_via is not None:
        payload["Nets"] = {"wire_len": wire_len, "num_via": num_via}
    path.write_text(json.dumps(payload), encoding="utf-8")


def _commit_generation(step_dir: Path, step_name: str, attempt: str = "att_1") -> dict[str, object]:
    gen_dir = step_dir / ".generations" / attempt
    gen_dir.mkdir(parents=True, exist_ok=True)
    manifest_bytes = json.dumps(
        {"attempt_id": attempt, "step_id": step_name, "files": []}, sort_keys=True
    ).encode()
    (gen_dir / "artifact-manifest.v1.json").write_bytes(manifest_bytes)
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    version = {"active_generation_id": attempt, "manifest_sha256": digest}
    (step_dir / ".generations" / "head.json").write_text(
        json.dumps({"step_id": step_name, **version}), encoding="utf-8"
    )
    status = {"tool": ToolName.PLACEOPT.value, "state": StateEnum.Success.value, **version}
    (step_dir / "state.json").write_text(
        json.dumps({"step": step_name, **status}), encoding="utf-8"
    )
    return {
        "name": step_name,
        "directory": step_dir.name,
        **status,
    }


def test_parse_telemetry_extracts_dr_fields_and_rejects_invalid_values(tmp_path):
    path = tmp_path / "telemetry.json"
    path.write_text(
        json.dumps(
            {
                "completed": True,
                "terminal_stage": "detailed_route",
                "dr_drc_clean": True,
                "dr_total_violations": 0,
                "stages": [
                    {
                        "stage": "detailed_route",
                        "dr_mode": "verified_native_gr",
                        "gr_overflow": 0.0,
                        "dr_drc_clean": True,
                        "dr_within_net_violations": 0,
                        "dr_among_net_violations": 0,
                        "dr_total_violations": 0,
                        "dr_via_count": 4120,
                        "dr_patch_count": 2,
                        "dr_wirelength_um": 18234.5,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    tel = parse_telemetry_file(path)
    assert tel.dr_drc_clean is True
    assert tel.dr_within_net_violations == 0
    assert tel.dr_among_net_violations == 0
    assert tel.dr_total_violations == 0
    assert tel.dr_via_count == 4120
    assert tel.dr_patch_count == 2
    assert tel.dr_wirelength_um == 18234.5
    assert tel.stages[0].dr_via_count == 4120

    bad_path = tmp_path / "bad_telemetry.json"
    bad_path.write_text(
        json.dumps(
            {
                "stages": [
                    {
                        "stage": "detailed_route",
                        "dr_drc_clean": "yes",
                        "dr_total_violations": True,
                        "dr_via_count": -5,
                        "dr_patch_count": 1.5,
                        "dr_wirelength_um": -10.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    bad = parse_telemetry_file(bad_path)
    assert bad.dr_drc_clean is None
    assert bad.dr_total_violations is None
    assert bad.dr_via_count is None
    assert bad.dr_patch_count is None
    assert bad.dr_wirelength_um is None


@pytest.mark.parametrize(("clock_count", "clock_area"), [(16, 42.5), (0, 0.0)])
def test_placeopt_cts_qor_summary_is_valid_for_clocked_and_combinational_designs(
    workspace, make_step, clock_count, clock_area
):
    step = make_step(StepEnum.CTS.value)
    assert step.feature.db is not None
    _write_db_summary(step.feature.db, clock_count=clock_count, clock_area=clock_area)
    (step.directory / "analysis" / "telemetry.json").write_text(
        json.dumps(
            {
                "completed": True,
                "terminal_stage": "post_cts",
                "invoked_icts": True,
                "stages": [{"stage": "post_cts", "setup_wns_ps": 120.0, "gr_overflow": 0.0}],
            }
        ),
        encoding="utf-8",
    )

    assert placeopt_metrics.build_step_metrics(workspace, step) is not None
    summary = json.loads((step.directory / "analysis" / "qor_summary.json").read_text())
    assert summary["analysis_status"] == "valid"
    assert summary["missing_metrics"] == []
    qor = json.loads((step.directory / "analysis" / "qor_metrics.json").read_text())
    assert qor["integrity"]["status"] == "pass"


@pytest.mark.parametrize(
    ("gr_overflow", "dr_violations"),
    [
        (0.0, 0),
        (3.2, 5),
    ],
)
def test_placeopt_routing_publishes_canonical_dr_metrics_without_fabricating_la(
    workspace, make_step, gr_overflow, dr_violations
):
    step = make_step(StepEnum.ROUTING.value)
    assert step.feature.db is not None
    assert step.feature.step is not None
    _write_db_summary(step.feature.db, wire_len=19500.25, num_via=4200)
    (step.directory / "analysis" / "telemetry.json").write_text(
        json.dumps(
            {
                "completed": True,
                "terminal_stage": "detailed_route",
                "dr_drc_clean": dr_violations == 0,
                "dr_total_violations": dr_violations,
                "stages": [
                    {
                        "stage": "detailed_route",
                        "dr_mode": "verified_native_gr",
                        "gr_overflow": gr_overflow,
                        "setup_wns_ps": -50.0,
                        "dr_drc_clean": dr_violations == 0,
                        "dr_within_net_violations": dr_violations,
                        "dr_among_net_violations": 0,
                        "dr_total_violations": dr_violations,
                        "dr_via_count": 4120,
                        "dr_patch_count": 2,
                        "dr_wirelength_um": 18234.5,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert placeopt_metrics.build_step_metrics(workspace, step) is not None

    qor = json.loads((step.directory / "analysis" / "qor_metrics.json").read_text())
    summary = json.loads((step.directory / "analysis" / "qor_summary.json").read_text())
    step_feature = json.loads(step.feature.step.read_text())
    assert qor["integrity"] == {
        "status": "pass",
        "invalid_metric_source_ids": [],
        "invalid_detail_ids": [],
    }
    assert summary["analysis_status"] == "valid"
    assert summary["missing_metrics"] == []
    assert step_feature["routing"]["stage_measured"] == {"DR": True, "LA": False}

    by_id = {row["id"]: row for row in qor["metrics"]}
    assert by_id["route_wirelength"]["value"] == 19500.25
    assert by_id["route_via_count"]["value"] == 4200
    assert by_id["route_dr_total_violation_count"]["value"] == dr_violations
    assert by_id["route_dr_total_patch_count"]["value"] == 2
    assert by_id["route_dr_total_wirelength"]["value"] == 18234.5
    assert by_id["route_dr_total_via_count"]["value"] == 4120
    assert "route_la_total_overflow" not in by_id
    assert by_id["route_dr_total_violation_count"]["source"]["selector"] == (
        "/routing/DR/0/total_violation_num"
    )
    assert by_id["placeopt_gr_overflow"]["value"] == gr_overflow

    # GR overflow must never be misclassified as verified iRT LA overflow.
    assert verified_route_overflow(step_feature, gr_overflow) is None

    # Clean post-route DR still discounts placement congestion history.
    qor_inputs = QorInputs()
    qor_inputs.metrics["place_congestion_egr_overflow_total"] = MetricRecord(
        metric_id="place_congestion_egr_overflow_total",
        value=50.0,
        unit="count",
        step=StepEnum.PLACEMENT.value,
        project_role="trend",
        corner=None,
        source={},
        scope="placement",
    )
    dr_row = by_id["route_dr_total_violation_count"]
    qor_inputs.metrics["route_dr_total_violation_count"] = MetricRecord(
        metric_id="route_dr_total_violation_count",
        value=float(dr_row["value"]),
        unit=dr_row["unit"],
        step=StepEnum.ROUTING.value,
        project_role=dr_row["project_role"],
        corner=dr_row["corner"],
        source=dr_row["source"],
        scope=dr_row["scope"],
    )
    _, place_sev, effective = congestion_severity(qor_inputs, post_route=True)
    assert place_sev is not None and effective is not None
    if dr_violations == 0:
        assert effective < place_sev

    dirs = StepDirectories.from_records(
        workspace.directory,
        [{"name": StepEnum.ROUTING.value, "directory": step.directory.name}],
    )
    trajectory = extract_stage_trajectory(
        workspace.directory, dirs, {StepEnum.ROUTING.value: StateEnum.Success.value}
    )
    assert trajectory is not None and len(trajectory.points) == 1
    if dr_violations > 0:
        assert trajectory.points[0].congestion_severity is not None
        assert trajectory.points[0].congestion_severity > 0.2

    report = extract_design_report_data(
        {
            "workspace_info": {"name": "ws", "path": str(workspace.directory)},
            "design_info": {"name": "chip", "top_module": "core", "pdk": "ics55"},
            "parameters": {},
            "flow": {"steps": []},
            "step_metrics": {StepEnum.ROUTING.value: qor},
            "step_summaries": {},
            "sta_corner_reports": {},
            "version_info": {"ecc": "0.2.0", "ecc_tools": "0.2.0"},
        }
    )
    assert report.routing.routed_wirelength_um == 18234.5
    assert report.routing.via_count == 4120
    assert report.routing.route_drc_count == dr_violations
    assert report.congestion.global_overflow_total == gr_overflow


def test_placeopt_routing_preserves_native_irt_on_refresh_and_clears_stale_on_fresh_run(
    workspace, make_step
):
    step = make_step(StepEnum.ROUTING.value)
    assert step.feature.db is not None
    assert step.feature.step is not None
    _write_db_summary(step.feature.db, wire_len=1000.0, num_via=100)
    (step.directory / "analysis" / "telemetry.json").write_text(
        json.dumps(
            {
                "stages": [
                    {
                        "stage": "detailed_route",
                        "dr_total_violations": 0,
                        "dr_via_count": 90,
                        "dr_patch_count": 0,
                        "dr_wirelength_um": 950.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # Pre-existing native iRT facts are preserved during read-only analysis refresh.
    native_irt = {
        "run": {"state": "Success", "runtime_seconds": 12.0},
        "routing": {
            "stage_measured": {"DR": True, "LA": True},
            "committed_dr_iter": 1,
            "wirelength_unit": "um",
            "DR": [
                {
                    "iter": 1,
                    "total_violation_num": 0,
                    "total_patch_num": 0,
                    "total_wire_length": 777.0,
                    "total_via_num": 77,
                }
            ],
            "LA": {"total_overflow": 0, "total_demand": 500},
        },
    }
    step.feature.step.write_text(json.dumps(native_irt), encoding="utf-8")
    assert placeopt_metrics.build_step_metrics(workspace, step) is not None
    saved = json.loads(step.feature.step.read_text())
    assert saved["routing"] == native_irt["routing"]

    # Fresh PlaceOpt routing publication clears stale routing facts while keeping run metadata.
    placeopt_artifacts._clear_stale_routing_facts(step)
    cleared = json.loads(step.feature.step.read_text())
    assert "routing" not in cleared
    assert cleared["run"] == native_irt["run"]

    assert placeopt_metrics.build_step_metrics(workspace, step) is not None
    refreshed = json.loads(step.feature.step.read_text())
    assert refreshed["routing"]["source"] == "placeopt"
    assert refreshed["routing"]["DR"][0]["total_wire_length"] == 950.0


def test_placeopt_quality_measure_and_signoff_issues_stay_clean_while_legacy_ecc_unchanged(
    workspace, make_step
):
    cts = make_step(StepEnum.CTS.value)
    routing = make_step(StepEnum.ROUTING.value)
    assert cts.feature.db is not None and routing.feature.db is not None
    (cts.directory / "req.json").write_text(
        json.dumps({"step": StepEnum.CTS.value, "attempt_id": "att_1"}), encoding="utf-8"
    )
    (routing.directory / "req.json").write_text(
        json.dumps({"step": StepEnum.ROUTING.value, "attempt_id": "att_1"}), encoding="utf-8"
    )
    _write_db_summary(cts.feature.db)
    _write_db_summary(routing.feature.db, wire_len=1200.0, num_via=200)
    (cts.directory / "analysis" / "telemetry.json").write_text(
        json.dumps({"stages": [{"stage": "post_cts", "gr_overflow": 0.0}]}),
        encoding="utf-8",
    )
    (routing.directory / "analysis" / "telemetry.json").write_text(
        json.dumps(
            {
                "stages": [
                    {
                        "stage": "detailed_route",
                        "gr_overflow": 0.0,
                        "dr_total_violations": 0,
                        "dr_via_count": 200,
                        "dr_patch_count": 0,
                        "dr_wirelength_um": 1150.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert placeopt_metrics.build_step_metrics(workspace, cts) is not None
    assert placeopt_metrics.build_step_metrics(workspace, routing) is not None

    flow_steps = [
        _commit_generation(cts.directory, StepEnum.CTS.value),
        _commit_generation(routing.directory, StepEnum.ROUTING.value),
    ]
    home = workspace.directory / "home"
    home.mkdir(exist_ok=True)
    flow_doc = {"schema_version": 3, "steps": flow_steps}
    (home / "flow.json").write_text(json.dumps(flow_doc), encoding="utf-8")

    # Quality analyzer produces zero metric_invalid / missing issues on PlaceOpt steps.
    qws = QualityWorkspace(workspace.directory, "ws", {}, {})
    measured = measure(qws)
    assert measured.invalid_steps == set()
    assert qws.issues == []
    assert measured.values["route_dr_total_violation_count"] == 0

    # Signoff collector produces zero missing-metric issues.
    collector = SignoffPackageCollector(workspace)
    assert collector._qor_summary_issues(workspace.directory, flow_doc) == []

    # Legacy ecc tool expectations remain 100% intact (10 iCTS + 8 iRT metrics).
    assert (
        expected_qor_metrics_for_step(StepEnum.CTS.value, ToolName.ECC.value)
        == (QOR_EXPECTED_METRICS_BY_STEP[StepEnum.CTS.value])
    )
    assert (
        expected_qor_metrics_for_step(StepEnum.ROUTING.value, ToolName.ECC.value)
        == (QOR_EXPECTED_METRICS_BY_STEP[StepEnum.ROUTING.value])
    )
    assert "route_la_total_demand" in expected_qor_metrics_for_step(
        StepEnum.ROUTING.value, ToolName.ECC.value
    )
    assert "route_la_total_overflow" in expected_qor_metrics_for_step(
        StepEnum.ROUTING.value, ToolName.ECC.value
    )
    assert "route_la_total_overflow" not in expected_qor_metrics_for_step(
        StepEnum.ROUTING.value, ToolName.PLACEOPT.value
    )

    legacy_cts = ecc_builder.build_step(
        workspace,
        StepEnum.CTS.value,
        workspace.directory / "seed.def",
        workspace.directory / "seed.v",
        step_directory=workspace.directory / "legacy_cts",
    )
    ecc_builder.build_step_space(legacy_cts)
    assert legacy_cts.feature.db is not None
    assert legacy_cts.directory is not None
    _write_db_summary(legacy_cts.feature.db)
    assert ecc_metrics.build_step_metrics(workspace, legacy_cts) is not None
    legacy_summary = json.loads(
        (legacy_cts.directory / "analysis" / "qor_summary.json").read_text()
    )
    assert legacy_summary["analysis_status"] == "incomplete"
    missing_ids = {row["metric_id"] for row in legacy_summary["missing_metrics"]}
    assert "cts_buffer_count" in missing_ids
