import json

import pytest

from chipcompiler.data import OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import builder
from chipcompiler.tools.ecc.metrics import build_metrics_sta
from chipcompiler.tools.ecc.sta_qor import parse_sta_report_violating_endpoints

CORNER = "MAX_125/RCworst"


@pytest.fixture
def sta(tmp_path):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    config = tmp_path / "sta_ecc.json"
    config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125, "path": ["max.lib"]}],
                "signoff": [{"MAX": ["RCworst"]}],
            }
        )
    )
    workspace.config[StepEnum.STA.value] = config
    step = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    builder.build_step_space(step)
    assert step.report.dir is not None
    report = step.report.dir / CORNER
    report.mkdir(parents=True)
    return workspace, step, report


def _payload(sta, *, paths, setup_nvp, hold_nvp=0, path_limit=20):
    workspace, step, _ = sta
    assert step.feature.dir is not None
    feature = step.feature.dir / CORNER
    feature.mkdir(parents=True)
    if setup_nvp is not None:
        (feature / "qor_summary.json").write_text(
            json.dumps(
                {
                    "path_groups": [],
                    "summary": {
                        "setup": {"wns": 0, "tns": 0, "nvp": setup_nvp, "frequency_mhz": 100},
                        "hold": {"wns": 0, "tns": 0, "nvp": hold_nvp},
                    },
                }
            )
        )
    if paths is not None:
        (feature / "timing_paths.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "corner": CORNER,
                    "path_limit": path_limit,
                    "paths": paths,
                }
            )
        )
    assert build_metrics_sta(workspace, step) is not None
    return json.loads(step.analysis.sta_timing_issues.read_text())


def _path(name, slack=-0.1):
    return {
        "path_id": name,
        "analysis_type": "setup",
        "path_group": "clk",
        "start_point": "src:Q",
        "end_point": f"{name}:D",
        "launch_clock": "clk",
        "capture_clock": "clk",
        "check_type": "setup",
        "slack_ns": slack,
        "stages": [],
    }


def _block(name, slack="-0.100", *, group="clk", status="VIOLATED"):
    return f"""  Startpoint: long_launch_register
               (rising edge-triggered flip-flop clocked by clk)
  Endpoint: {name} (rising edge-triggered flip-flop clocked by clk)
  Path Group: {group}
  Path Type: max

  Point                          Incr        Path
  -----------------------------------------------
  long_launch_register/Q (DFF)  0.300       0.300 r
  {name}/D (DFF)                0.100       0.400 r

  data arrival time                          0.400
  {name}/CK (DFF)               0.000       0.300 r
  data required time                         0.300
  data arrival time                         -0.400
  -----------------------------------------------
  slack ({status})                           {slack}

"""


def test_data_pin_identity_first_arrival_and_rounded_violations(sta):
    _, _, report = sta
    (report / "timing_max_in2out.rpt").touch()
    (report / "timing_max_in2reg.rpt").write_text("MaxPaths : 50\nNo constrained paths.\n")
    (report / "timing_max_reg2reg.rpt").write_text(
        "MaxPaths : 10\n"
        + _block("u_reg", "-0.200")
        + _block("u_reg", "-0.400")
        + _block("u_reg", "-0.000", group="other")
        + _block("clean", "0.010", status="MET")
    )
    entries, meta = parse_sta_report_violating_endpoints(report, analysis_type="setup")
    assert meta == {"files_present": 3, "max_paths_limits": [10, 50], "violated_records": 3}
    pin = {"start_point": "long_launch_register", "end_point": "u_reg/D"}
    assert entries == [
        {**pin, "path_group": "clk", "slack_ns": -0.4},
        {**pin, "path_group": "other", "slack_ns": -0.0},
    ]
    payload = _payload(sta, paths=[_path("u_reg"), _path("warning", 0.01)], setup_nvp=2)
    assert payload["total_issue_count"] == 2
    assert payload["coverage"][0]["detailed_violating_paths"] == 1
    assert payload["violating_endpoints"] == [
        {
            **entries[0],
            "corner": CORNER,
            "analysis_type": "setup",
            "end_point": "u_reg:D",
            "issue_id": f"sta_timing:{CORNER}:setup:u_reg",
        },
        {**entries[1], "corner": CORNER, "analysis_type": "setup"},
    ]
    assert payload["issues"][0]["slack_ns"] == -0.1


@pytest.mark.parametrize(
    ("limit", "sizes", "reported", "report_reason"),
    [
        (100, [0, 0, 0, 54], 54, ""),
        (5, [5, 5, 0, 2], 20, "Text report reached MaxPaths=5; "),
        (5, [3, 3, 3, 3], 20, "Text reports do not cover all violating endpoints; "),
    ],
)
def test_endpoint_coverage_beyond_json_sample(sta, limit, sizes, reported, report_reason):
    _, _, report = sta
    names = [f"u_{index:02}" for index in range(54)]
    pins = iter(names)
    for kind, size in zip(("in2out", "in2reg", "reg2out", "reg2reg"), sizes, strict=True):
        blocks = "".join(_block(next(pins)) for _ in range(size))
        (report / f"timing_max_{kind}.rpt").write_text(
            f"MaxPaths : {limit}\n" + (blocks or "No constrained paths.\n")
        )
    payload = _payload(sta, paths=[_path(name) for name in reversed(names[:20])], setup_nvp=54)
    truncated = reported < 54
    assert payload["coverage"][0] == {
        "corner": CORNER,
        "analysis_type": "setup",
        "total_violating_endpoints": 54,
        "reported_violating_endpoints": reported,
        "detailed_violating_paths": 20,
        "detailed_violating_endpoints": 20,
        "detailed_path_limit": 20,
        "report_files_present": 4,
        "report_max_paths": [limit],
        "endpoints_truncated": truncated,
        "details_truncated": True,
        "coverage_status": "truncated" if truncated else "details_truncated",
        "truncation_reason": report_reason + "timing_paths.json reached path_limit=20",
    }
    assert payload["total_violating_endpoints"] == 54
    assert payload["reported_violating_endpoints"] == reported
    assert payload["details_truncated"] is True
    assert payload["endpoints_truncated"] is truncated
    assert payload["issues_truncated"] is True
    assert payload["total_issue_count"] == len(payload["issues"]) == 20
    assert [entry["end_point"].replace(":", "/") for entry in payload["violating_endpoints"]] == [
        f"{name}/D" for name in names[:reported]
    ]


@pytest.mark.parametrize(
    ("nvp", "status", "reason"),
    [
        (None, "unknown", "Missing qor_summary.json"),
        (0, "inconsistent", "exceed qor_summary.json nvp"),
        (2, "truncated", "Missing text reports"),
    ],
)
def test_absent_or_conflicting_evidence(sta, nvp, status, reason):
    payload = _payload(sta, paths=[_path("u_reg")], setup_nvp=nvp)
    setup, hold = payload["coverage"]
    assert payload["total_violating_endpoints"] == setup["total_violating_endpoints"] == nvp
    assert payload["reported_violating_endpoints"] == 1
    assert setup["coverage_status"] == status
    assert reason in setup["truncation_reason"]
    assert hold["coverage_status"] == ("unknown" if nvp is None else "complete")


def test_zero_violations_are_complete_without_reports(sta):
    payload = _payload(sta, paths=[], setup_nvp=0)
    assert payload["reported_violating_endpoints"] == payload["total_violating_endpoints"] == 0
    assert (
        payload["endpoints_truncated"]
        is payload["details_truncated"]
        is payload["issues_truncated"]
        is False
    )
    assert [row["analysis_type"] for row in payload["coverage"]] == ["setup", "hold"]
    for row in payload["coverage"]:
        assert row["coverage_status"] == "complete"
        assert row["truncation_reason"] is None
        assert row["endpoints_truncated"] is row["details_truncated"] is False


def test_summary_only_corner_recovers_hold_paths(sta):
    _, _, report = sta
    (report / "timing_min_reg2reg.rpt").write_text(
        _block("u_reg").replace("Type: max", "Type: min")
    )
    payload = _payload(sta, paths=None, setup_nvp=0, hold_nvp=1)
    setup, hold = payload["coverage"]
    assert setup["coverage_status"] == "complete"
    assert hold["coverage_status"] == "details_truncated"
    assert hold["truncation_reason"] == "Missing timing_paths.json"
    assert payload["total_violating_endpoints"] == payload["reported_violating_endpoints"] == 1
    assert payload["violating_endpoints"][0]["analysis_type"] == "hold"


def test_duplicate_json_paths_do_not_hide_unsampled_text_endpoint(sta):
    _, _, report = sta
    (report / "timing_max_reg2reg.rpt").write_text(_block("u_b", "-0.2"))
    paths = [_path("u_a", -0.3), {**_path("u_a", -0.5), "path_id": "worst"}]
    payload = _payload(sta, paths=paths, setup_nvp=2)
    setup = payload["coverage"][0]
    assert setup["detailed_violating_paths"] == 2
    assert setup["detailed_violating_endpoints"] == 1
    assert setup["reported_violating_endpoints"] == 2
    assert setup["endpoints_truncated"] is False
    assert setup["details_truncated"] is True
    assert setup["coverage_status"] == "details_truncated"
    assert payload["issues_truncated"] is True
    assert "fewer violating endpoints than nvp" in setup["truncation_reason"]
    first, second = payload["violating_endpoints"]
    assert first["end_point"] == "u_a:D"
    assert first["issue_id"] == f"sta_timing:{CORNER}:setup:worst"
    assert first["slack_ns"] == -0.5
    assert second["end_point"] == "u_b/D"
    assert "issue_id" not in second


def test_configured_corner_without_json_recovers_text_evidence_and_keeps_total_unknown(
    tmp_path,
):
    workspace = Workspace(directory=tmp_path, design=OriginDesign(name="gcd", top_module="gcd"))
    config = tmp_path / "sta_ecc.json"
    config.write_text(
        json.dumps(
            {
                "liberty": [{"corner": "MAX", "temperature": 125, "path": ["max.lib"]}],
                "signoff": [{"MAX": ["RCworst", "Cworst"]}],
            }
        )
    )
    workspace.config[StepEnum.STA.value] = config
    step = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.STA.value,
        input_def=tmp_path / "input.def",
        input_verilog=tmp_path / "input.v",
    )
    builder.build_step_space(step)
    assert step.feature.dir is not None
    assert step.report.dir is not None

    # Clean JSON for RCworst; text-only violation (no JSON files) for Cworst.
    rcworst_feature = step.feature.dir / "MAX_125/RCworst"
    rcworst_feature.mkdir(parents=True)
    (rcworst_feature / "qor_summary.json").write_text(
        json.dumps(
            {
                "path_groups": [],
                "summary": {
                    "setup": {"wns": 0.5, "tns": 0.0, "nvp": 0, "frequency_mhz": 100},
                    "hold": {"wns": 0.2, "tns": 0.0, "nvp": 0},
                },
                "design_statistics": {"tran": 0, "cap": 0, "fanout": 0},
            }
        )
    )
    (rcworst_feature / "timing_paths.json").write_text(
        json.dumps(
            {"schema_version": 1, "corner": "MAX_125/RCworst", "path_limit": 20, "paths": []}
        )
    )
    cworst_report = step.report.dir / "MAX_125/Cworst"
    cworst_report.mkdir(parents=True)
    (cworst_report / "timing_max_reg2reg.rpt").write_text(_block("B", "-0.4"))

    assert build_metrics_sta(workspace, step) is not None
    assert step.analysis.sta_timing_issues is not None
    payload = json.loads(step.analysis.sta_timing_issues.read_text())

    assert payload["missing_corners"] == ["MAX_125/Cworst"]
    assert payload["total_violating_endpoints"] is None
    assert payload["reported_violating_endpoints"] == 1
    assert payload["issues_truncated"] is True
    assert [
        (row["corner"], row["analysis_type"], row["coverage_status"]) for row in payload["coverage"]
    ] == [
        ("MAX_125/Cworst", "setup", "unknown"),
        ("MAX_125/Cworst", "hold", "unknown"),
        ("MAX_125/RCworst", "setup", "complete"),
        ("MAX_125/RCworst", "hold", "complete"),
    ]
    cworst_setup = payload["coverage"][0]
    assert cworst_setup["total_violating_endpoints"] is None
    assert cworst_setup["reported_violating_endpoints"] == 1
    assert cworst_setup["detailed_violating_paths"] == 0
    assert cworst_setup["detailed_violating_endpoints"] == 0
    assert cworst_setup["details_truncated"] is True
    assert "Missing qor_summary.json" in cworst_setup["truncation_reason"]
    assert "Missing timing_paths.json" in cworst_setup["truncation_reason"]
    (endpoint,) = payload["violating_endpoints"]
    assert (endpoint["corner"], endpoint["analysis_type"], endpoint["end_point"]) == (
        "MAX_125/Cworst",
        "setup",
        "B/D",
    )


def test_json_endpoints_outlive_the_detail_cap(sta):
    paths = [_path(f"u_{index}", -index) for index in range(1, 502)]
    payload = _payload(sta, paths=paths, setup_nvp=501, path_limit=501)
    assert len(payload["issues"]) == 500
    assert payload["issues_truncated"] is True
    assert payload["coverage"][0]["coverage_status"] == "complete"
    assert len(payload["violating_endpoints"]) == 501
    assert payload["violating_endpoints"][-1]["end_point"] == "u_1:D"
    assert "issue_id" not in payload["violating_endpoints"][-1]
