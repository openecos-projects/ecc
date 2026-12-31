import json

import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import metrics as ecc_metrics
from chipcompiler.tools.ecc.builder import build_step, build_step_space


def test_ecc_metrics_extract_sta_multi_corner_summary(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    sta_config = tmp_path / "config" / "sta_ecc.json"
    sta_config.parent.mkdir(parents=True, exist_ok=True)
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "temperature": 125},
                    {"corner": "MIN", "temperature": -40},
                ],
                "signoff": [{"MAX": ["RCworst"], "MIN": ["Cbest"]}],
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = sta_config
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.feature.step is not None
    step.feature.step.write_text(
        json.dumps(
            {"constraints": {"sdc": {"availability": "available", "target_frequency_mhz": 800}}}
        ),
        encoding="utf-8",
    )

    assert step.feature.dir is not None
    reports = {
        step.feature.dir / "MAX_125" / "RCworst" / "qor_summary.json": {
            "path_groups": [
                {
                    "name": "core",
                    "setup": {"wns": -0.2, "tns": -1.2, "nvp": 3, "frequency_mhz": 750},
                    "hold": {"wns": 0.1, "tns": 0.0, "nvp": 0},
                },
                {
                    "name": "io",
                    "setup": {"wns": -0.1, "tns": -0.4, "nvp": 1, "frequency_mhz": 800},
                    "hold": {"wns": -0.2, "tns": -0.2, "nvp": 2},
                },
            ],
            "summary": {
                "setup": {"wns": -0.2, "tns": -1.2, "nvp": 3, "frequency_mhz": 750},
                "hold": {"wns": 0.1, "tns": 0.0, "nvp": 0},
            },
            "design_statistics": {"tran": 2, "cap": 1, "fanout": 0},
        },
        step.feature.dir / "MIN_m40" / "Cbest" / "qor_summary.json": {
            "path_groups": [
                {
                    "name": "core",
                    "setup": {"wns": 0.3, "tns": 0.0, "nvp": 0, "frequency_mhz": 900},
                    "hold": {"wns": -0.05, "tns": -0.1, "nvp": 1},
                },
                {
                    "name": "io",
                    "setup": {"wns": 0.2, "tns": -0.1, "nvp": 0, "frequency_mhz": 880},
                    "hold": {"wns": 0.2, "tns": 0.0, "nvp": 0},
                },
            ],
            "summary": {
                "setup": {"wns": 0.3, "tns": 0.0, "nvp": 0, "frequency_mhz": 900},
                "hold": {"wns": -0.05, "tns": -0.1, "nvp": 1},
            },
            "design_statistics": {"tran": 1, "cap": 0, "fanout": 0},
        },
    }
    for report_path, payload in reports.items():
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload), encoding="utf-8")
    timing_paths = {
        "MAX_125/RCworst": {
            "schema_version": 1,
            "corner": "MAX_125/RCworst",
            "path_limit": 20,
            "paths": [
                {
                    "path_id": "setup_path",
                    "analysis_type": "setup",
                    "path_group": "core",
                    "start_point": "u_launch:CK",
                    "end_point": "u_capture:D",
                    "launch_clock": "clk",
                    "capture_clock": "clk",
                    "check_type": "setup",
                    "slack_ns": -0.2,
                    "arrival_ns": 1.2,
                    "required_ns": 1.0,
                    "cppr_ns": 0.0,
                    "launch_clock_network_delay_ns": 0.12,
                    "capture_clock_network_delay_ns": 0.18,
                    "stages": [
                        {
                            "kind": "cell_arc",
                            "pin": "u_buf:Y",
                            "instance": "u_buf",
                            "cell": "BUFX3",
                            "incremental_delay_ns": 0.12,
                            "arrival_ns": 1.2,
                            "transition": "rise",
                        }
                    ],
                }
            ],
        },
        "MIN_m40/Cbest": {
            "schema_version": 1,
            "corner": "MIN_m40/Cbest",
            "path_limit": 20,
            "paths": [
                {
                    "path_id": "hold_path",
                    "analysis_type": "hold",
                    "path_group": "core",
                    "start_point": "u_launch:CK",
                    "end_point": "u_capture:D",
                    "launch_clock": "clk",
                    "capture_clock": "clk",
                    "check_type": "hold",
                    "slack_ns": -0.05,
                    "arrival_ns": 0.25,
                    "required_ns": 0.2,
                    "cppr_ns": 0.0,
                    "launch_clock_network_delay_ns": 0.08,
                    "capture_clock_network_delay_ns": 0.04,
                    "stages": [
                        {
                            "kind": "net_arc",
                            "pin": "u_net:Y",
                            "instance": "u_net",
                            "cell": "",
                            "incremental_delay_ns": 0.08,
                            "arrival_ns": 0.25,
                            "transition": "fall",
                        }
                    ],
                }
            ],
        },
    }
    for corner, payload in timing_paths.items():
        path = step.feature.dir / corner / "timing_paths.json"
        path.write_text(json.dumps(payload), encoding="utf-8")

    metrics = ecc_metrics.build_metrics_sta(workspace, step)
    assert metrics is not None

    assert metrics.data["max_WNS"] == -0.2
    assert metrics.data["max_TNS"] == -1.2
    assert metrics.data["min_WNS"] == -0.05
    assert metrics.data["min_TNS"] == -0.1
    assert metrics.data["Frequency [MHz]"] == 750
    assert metrics.data["sta_corner_count"] == 2
    assert metrics.data["sta_expected_corner_count"] == 2
    assert metrics.data["sta_missing_corner_count"] == 0
    assert metrics.data["setup_violation_count"] == 3
    assert metrics.data["hold_violation_count"] == 1
    assert metrics.data["sta_max_transition_violation_count"] == 3
    assert metrics.data["sta_max_capacitance_violation_count"] == 1
    assert metrics.data["sta_max_fanout_violation_count"] == 0
    assert metrics.data["sta_worst_setup_corner"] == "MAX_125/RCworst"
    assert metrics.data["sta_worst_hold_corner"] == "MIN_m40/Cbest"
    assert step.analysis.metrics is not None
    assert step.analysis.metrics.name == "qor_metrics.json"
    sta_path_group_metrics = metrics.data["sta_path_group_metrics"]
    assert len(sta_path_group_metrics["records"]) == 4
    core_group = next(
        group for group in sta_path_group_metrics["path_groups"] if group["path_group"] == "core"
    )
    assert core_group == {
        "path_group": "core",
        "corner_count": 2,
        "setup": {
            "worst_wns": -0.2,
            "worst_wns_corner": "MAX_125/RCworst",
            "worst_tns": -1.2,
            "worst_tns_corner": "MAX_125/RCworst",
            "minimum_frequency_mhz": 750,
            "minimum_frequency_mhz_corner": "MAX_125/RCworst",
            "nvp_total": 3,
        },
        "hold": {
            "worst_wns": -0.05,
            "worst_wns_corner": "MIN_m40/Cbest",
            "worst_tns": -0.1,
            "worst_tns_corner": "MIN_m40/Cbest",
            "nvp_total": 1,
        },
    }
    io_record = next(
        record
        for record in sta_path_group_metrics["records"]
        if record["path_group"] == "io" and record["corner"] == "MAX_125/RCworst"
    )
    assert io_record["setup"] == {
        "wns": -0.1,
        "tns": -0.4,
        "nvp": 1,
        "frequency_mhz": 800,
    }
    assert io_record["hold"] == {"wns": -0.2, "tns": -0.2, "nvp": 2}
    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    assert records["sta_setup_wns"]["value"] == -0.2
    assert records["sta_hold_wns"]["value"] == -0.05
    assert records["sta_frequency_mhz"]["value"] == 750
    assert records["sta_target_frequency_mhz"]["value"] == 800
    # SDC target 800MHz (1.25ns) with worst setup WNS -0.2ns: the retarget
    # keeps the 0.20 guard (0.25ns), so the period becomes 1.25 + 0.2 + 0.25.
    assert metrics.data["Suggested Frequency [MHz]"] == pytest.approx(588.235294, abs=1e-4)
    suggested = records["sta_suggested_frequency_mhz"]
    assert suggested["value"] == pytest.approx(588.235294, abs=1e-4)
    assert suggested["direction"] == "trend_only"
    assert suggested["analysis_group"] == "sta_frequency_margin"
    assert suggested["rating"] == {"gate": False, "score": False, "trend": True}
    assert suggested["source"] == {
        "kind": "feature",
        "path": "feature/sta.step.json",
        "selector": "/sta/signoff_metrics/setup/worst_wns_ns",
    }
    assert records["sta_target_frequency_mhz"]["source"] == {
        "kind": "feature",
        "path": "feature/sta.step.json",
        "selector": "/constraints/sdc/target_frequency_mhz",
    }
    assert records["sta_corner_count"]["value"] == 2
    assert records["sta_setup_violation_count"]["value"] == 3
    assert records["sta_hold_violation_count"]["value"] == 1
    assert records["sta_setup_wns"]["corner"] == "MAX_125/RCworst"
    assert records["sta_hold_wns"]["corner"] == "MIN_m40/Cbest"
    assert records["sta_setup_wns"]["source"] == {
        "kind": "feature",
        "path": "feature/MAX_125/RCworst/qor_summary.json",
        "selector": "/summary/setup/wns",
    }
    assert records["sta_hold_wns"]["source"] == {
        "kind": "feature",
        "path": "feature/MIN_m40/Cbest/qor_summary.json",
        "selector": "/summary/hold/wns",
    }
    assert records["sta_setup_violation_count"]["source"] == {
        "kind": "feature",
        "path": "feature/sta.step.json",
        "selector": "/sta/signoff_metrics/setup/violation_count",
    }
    assert records["sta_corner_count"]["source"] == {
        "kind": "feature",
        "path": "feature/sta.step.json",
        "selector": "/sta/signoff_metrics/coverage/available_count",
    }
    assert step.feature.step is not None
    sta_feature = json.loads(step.feature.step.read_text(encoding="utf-8"))["sta"]
    assert {
        key: sta_feature[key]
        for key in (
            "corner_count",
            "expected_corner_count",
            "missing_corner_count",
            "setup_violation_count",
            "hold_violation_count",
            "loaded_corners",
            "missing_corners",
        )
    } == {
        "corner_count": 2,
        "expected_corner_count": 2,
        "missing_corner_count": 0,
        "setup_violation_count": 3,
        "hold_violation_count": 1,
        "loaded_corners": ["MAX_125/RCworst", "MIN_m40/Cbest"],
        "missing_corners": [],
    }
    assert sta_feature["signoff_metrics"]["coverage"]["status"] == "pass"
    assert "sta_path_group_metrics" not in records
    details = {
        detail["id"]: detail
        for detail in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["details"]
    }
    assert details["sta_path_group_metrics"]["presentation"] == "path_group_table"
    assert details["sta_path_group_metrics"]["feature_source"]["path"] == (
        "feature/MAX_125/RCworst/qor_summary.json"
    )
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["quality_status"] == "blocked"
    assert {gate["id"]: gate["state"] for gate in summary["gates"]} == {
        "qor.sta.setup_closed": "failed",
        "qor.sta.hold_closed": "failed",
        "qor.sta.drv_clean": "failed",
    }
    assert step.analysis.sta_timing_issues is not None
    issues = json.loads(step.analysis.sta_timing_issues.read_text(encoding="utf-8"))
    assert issues["near_fail_slack_ns"] == 0.05
    assert [issue["issue_id"] for issue in issues["issues"]] == [
        "sta_timing:MAX_125/RCworst:setup:setup_path",
        "sta_timing:MIN_m40/Cbest:hold:hold_path",
    ]
    assert issues["issues"][0]["dominant_stages"][0]["pin"] == "u_buf:Y"
    assert issues["issues"][0]["source_file"] == "feature/MAX_125/RCworst/timing_paths.json"
    assert issues["issues"][0]["launch_clock_network_delay_ns"] == 0.12
    assert issues["issues"][0]["capture_clock_network_delay_ns"] == 0.18
    assert issues["issues"][0]["clock_network_delay_delta_ns"] == 0.06
    assert issues["artifact_paths"] == [
        {
            "corner": "MAX_125/RCworst",
            "report_dir": "report/MAX_125/RCworst",
            "feature_dir": "feature/MAX_125/RCworst",
            "qor_summary_file": "feature/MAX_125/RCworst/qor_summary.json",
            "timing_paths_file": "feature/MAX_125/RCworst/timing_paths.json",
        },
        {
            "corner": "MIN_m40/Cbest",
            "report_dir": "report/MIN_m40/Cbest",
            "feature_dir": "feature/MIN_m40/Cbest",
            "qor_summary_file": "feature/MIN_m40/Cbest/qor_summary.json",
            "timing_paths_file": "feature/MIN_m40/Cbest/timing_paths.json",
        },
    ]


@pytest.mark.parametrize("frequency", [750, None])
def test_ecc_metrics_marks_missing_configured_sta_corner(tmp_path, frequency):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    sta_config = tmp_path / "config" / "sta_ecc.json"
    sta_config.parent.mkdir(parents=True, exist_ok=True)
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [
                    {"corner": "MAX", "temperature": 125},
                    {"corner": "MIN", "temperature": -40},
                ],
                "signoff": [{"MAX": ["RCworst"], "MIN": ["Cbest"]}],
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = sta_config
    assert step.feature.dir is not None
    feature_path = step.feature.dir / "MAX_125" / "RCworst" / "qor_summary.json"
    feature_path.parent.mkdir(parents=True, exist_ok=True)
    feature_path.write_text(
        json.dumps(
            {
                "path_groups": [],
                "summary": {
                    "setup": {"wns": 0.1, "tns": 0.0, "nvp": 0, "frequency_mhz": frequency},
                    "hold": {"wns": 0.1, "tns": 0.0, "nvp": 0},
                },
                "design_statistics": {},
            }
        ),
        encoding="utf-8",
    )

    metrics = ecc_metrics.build_metrics_sta(workspace, step)
    assert metrics is not None

    assert metrics.data["sta_corner_count"] == 1
    assert metrics.data["sta_expected_corner_count"] == 2
    assert metrics.data["sta_missing_corner_count"] == 1
    assert step.feature.step is not None
    feature = json.loads(step.feature.step.read_text(encoding="utf-8"))["sta"]
    assert feature["signoff_metrics"]["frequency"]["status"] == "incomplete"
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["quality_status"] == "incomplete"
    assert {gate["id"]: gate["state"] for gate in summary["gates"]} == {
        "qor.sta.setup_closed": "unavailable",
        "qor.sta.hold_closed": "unavailable",
        "qor.sta.drv_clean": "unavailable",
    }


@pytest.mark.parametrize(("max_mhz", "min_mhz"), [(700, 800), (None, None)])
def test_ecc_metrics_classifies_configured_sta_pvt_rc_corners(tmp_path, max_mhz, min_mhz):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    sta_config = tmp_path / "config" / "sta_ecc.json"
    sta_config.parent.mkdir(parents=True, exist_ok=True)
    sta_config.write_text(
        json.dumps(
            {
                "liberty": [
                    {
                        "corner": "MAX",
                        "temperature": 125,
                        "path": ["/pdk/lib/design_ss_rcworst_1p08_125.lib"],
                    },
                    {
                        "corner": "MIN",
                        "temperature": -40,
                        "path": ["/pdk/lib/design_ff_rcbest_1p32_m40.lib"],
                    },
                ],
                "signoff": [{"MAX": ["RCworst"], "MIN": ["RCbest"]}],
            }
        ),
        encoding="utf-8",
    )
    workspace.config[StepEnum.STA.value] = sta_config
    for corner, setup, hold in (
        (
            "MAX_125/RCworst",
            {"wns": 0.04, "tns": 0.0, "nvp": 0, "frequency_mhz": max_mhz},
            {"wns": 0.1, "tns": 0.0, "nvp": 0},
        ),
        (
            "MIN_m40/RCbest",
            {"wns": 0.2, "tns": 0.0, "nvp": 0, "frequency_mhz": min_mhz},
            {"wns": 0.03, "tns": 0.0, "nvp": 0},
        ),
    ):
        assert step.feature.dir is not None
        summary_path = step.feature.dir / corner / "qor_summary.json"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(
                {
                    "path_groups": [],
                    "summary": {"setup": setup, "hold": hold},
                    "design_statistics": {"tran": 0, "cap": 0, "fanout": 0},
                }
            ),
            encoding="utf-8",
        )

    metrics = ecc_metrics.build_metrics_sta(workspace, step)
    assert metrics is not None

    assert step.feature.step is not None
    feature = json.loads(step.feature.step.read_text(encoding="utf-8"))["sta"]
    signoff = feature["signoff_metrics"]
    assert signoff["coverage"] == {
        "status": "pass",
        "expected_count": 2,
        "available_count": 2,
        "missing_count": 0,
        "unparseable_count": 0,
        "missing_corners": [],
        "unparseable_corners": [],
    }
    corners = {corner["sta_corner"]: corner for corner in signoff["corners"]}
    assert corners["MAX_125/RCworst"] == {
        "sta_corner": "MAX_125/RCworst",
        "configured_role": "MAX",
        "process_corner": "SS",
        "voltage_v": 1.08,
        "temperature_c": 125,
        "rc_corner": "RCworst",
        "label": "MAX - SS - 1.08 V - 125 C - RCworst",
        "availability": "available",
        "reason": None,
        "summary_file": "feature/MAX_125/RCworst/qor_summary.json",
    }
    assert corners["MIN_m40/RCbest"]["process_corner"] == "FF"
    assert corners["MIN_m40/RCbest"]["voltage_v"] == 1.32
    assert step.analysis.qor_metrics is not None
    records = {
        record["id"]: record
        for record in json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))["metrics"]
    }
    if max_mhz is None and min_mhz is None:
        assert "sta_frequency_mhz" not in records
        assert signoff["frequency"] == {
            "status": "unavailable",
            "minimum_mhz": None,
            "corner": None,
        }
    assert (
        records["sta_corner_count"]["value"] == records["sta_expected_corner_count"]["value"] == 2
    )
    assert records["sta_missing_corner_count"]["value"] == 0
    assert records["sta_setup_wns"]["value"] == 0.04
    assert records["sta_hold_wns"]["value"] == 0.03
    assert signoff["drv"] == {
        "status": "pass",
        "max_transition_violation_count": 0,
        "max_capacitance_violation_count": 0,
        "max_fanout_violation_count": 0,
    }
    assert records["sta_setup_wns"]["analysis_group"] == "sta_setup_closure"
    assert records["sta_setup_wns"]["corner_context"] == {
        "configured_role": "MAX",
        "process_corner": "SS",
        "voltage_v": 1.08,
        "temperature_c": 125,
        "rc_corner": "RCworst",
        "label": "MAX - SS - 1.08 V - 125 C - RCworst",
    }
    assert records["sta_setup_wns"]["rating"] == {
        "gate": True,
        "score": True,
        "trend": True,
    }
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert summary["analysis_status"] == "valid"
    assert summary["missing_metrics"] == []
    assert summary["quality_status"] == "pass"
    assert {gate["id"]: gate["state"] for gate in summary["gates"]} == {
        "qor.sta.setup_closed": "pass",
        "qor.sta.hold_closed": "pass",
        "qor.sta.drv_clean": "pass",
    }
    assert metrics.data["sta_worst_setup_corner"] == "MAX_125/RCworst"


def test_ecc_metrics_sta_does_not_fallback_to_legacy_report_json(tmp_path):
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="gcd", top_module="gcd"),
    )
    step = build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    build_step_space(step)
    assert step.output.dir is not None
    legacy_path = step.output.dir / "MAX_125" / "RCworst" / "gcd.rpt.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "summary": [{"delay_type": "max", "freq": 750}],
                "slack": [{"delay_type": "max", "WNS": 0.1, "TNS": 0.0}],
            }
        ),
        encoding="utf-8",
    )

    metrics = ecc_metrics.build_metrics_sta(workspace, step)
    assert metrics is not None

    assert "max_WNS" not in metrics.data
    assert metrics.data["sta_corner_count"] == 0
    assert step.analysis.qor_metrics is not None
    qor_metrics = json.loads(step.analysis.qor_metrics.read_text(encoding="utf-8"))
    assert qor_metrics["details"] == []
    assert qor_metrics["integrity"] == {
        "status": "pass",
        "invalid_metric_source_ids": [],
        "invalid_detail_ids": [],
    }
    assert step.analysis.qor_summary is not None
    summary = json.loads(step.analysis.qor_summary.read_text(encoding="utf-8"))
    assert "sta_setup_wns" in {item["metric_id"] for item in summary["missing_metrics"]}
    assert summary["analysis_status"] == "incomplete"
    assert summary["quality_status"] == "incomplete"
