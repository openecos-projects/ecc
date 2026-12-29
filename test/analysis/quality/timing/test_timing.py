"""Contract tests for artifact-only STA evidence and the limits of path previews."""

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.analysis.quality.timing import analyze_timing
from chipcompiler.analysis.quality.timing.corners import MAX_CORNERS
from chipcompiler.analysis.quality.timing.paths import MAX_GROUPS, MAX_PATH_BYTES, MAX_PATHS

STA = Path("custom_sta_folder")
FEATURE = STA / "feature"
FIRST = "slow_98/RCtight"
SECOND = "fast_0/RClong"
DIGEST = hashlib.sha256(b"constraints").hexdigest()


def _write(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def _feature(corners: list[str]) -> dict:
    return {
        "constraints": {
            "sdc": {
                "availability": "available",
                "target_frequency_mhz": 123.4,
                "sha256": DIGEST,
                "size_bytes": 11,
            }
        },
        "sta": {
            "signoff_metrics": {
                "schema_version": 1,
                "coverage": {"status": "pass", "expected_count": len(corners)},
                "corners": [{"sta_corner": name} for name in corners],
            }
        },
    }


def _summary() -> dict:
    return {
        "summary": {
            "setup": {"wns": -0.008, "tns": -0.0, "nvp": 1.0},
            "hold": {"wns": 0.15, "tns": 0, "nvp": 0},
        },
        "design_statistics": {"tran": 4, "cap": 8, "fanout": 0, "tdrc": 12},
    }


def _path(identifier: str, side: str, slack: float) -> dict:
    return {
        "path_id": identifier,
        "analysis_type": side,
        "path_group": "core",
        "check_type": side,
        "launch_clock": "clock",
        "capture_clock": "budget",
        "launch_clock_network_delay_ns": 0.15,
        "capture_clock_network_delay_ns": 0,
        "slack_ns": slack,
        "arrival_ns": 2.0 - slack,
        "required_ns": 2.0,
        "cppr_ns": 0,
        "start_point": "u/core:Q",
        "end_point": "data[0]",
        "stages": [
            {"kind": "point", "pin": "u/core:C", "instance": "u/core"},
            {
                "kind": "cell_arc",
                "pin": "u/core:Q",
                "instance": "u/core",
                "cell": "flop",
                "incremental_delay_ns": 1.2,
            },
            {
                "kind": "net_arc",
                "pin": "data[0]",
                "instance": "",
                "incremental_delay_ns": 0.5,
            },
        ],
    }


def _paths(corner: str, *examples: dict) -> dict:
    return {
        "schema_version": 1,
        "corner": corner,
        "path_limit": len(examples),
        "paths": list(examples),
    }


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    folder = tmp_path / STA
    manifest = folder / ".generations/sample/artifact-manifest.v1.json"
    _write(manifest, {"attempt_id": "sample", "files": []})
    generation = {
        "active_generation_id": "sample",
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
    }
    _write(folder / ".generations/head.json", {"step_id": "sta", **generation})
    state = {"step": "sta", "state": "Success", "tool": "ecc", **generation}
    _write(folder / "state.json", state)
    _write(
        tmp_path / "home/flow.json",
        {"schema_version": 3, "steps": [{"name": "sta", "directory": STA.name, **state}]},
    )
    feature = tmp_path / FEATURE
    _write(feature / "sta.step.json", _feature([FIRST]))
    _write(feature / FIRST / "qor_summary.json", _summary())
    _write(
        feature / FIRST / "timing_paths.json",
        _paths(FIRST, _path("output", "setup", -0.007923), _path("hold", "hold", 0.15)),
    )
    return Workspace(tmp_path, "sample", {}, {})


def test_signed_precision_and_separate_extrema_are_read_only(ws: Workspace):
    feature = ws.path / FEATURE
    _write(feature / "sta.step.json", _feature([FIRST, SECOND]))
    other = {
        "summary": {
            "setup": {"wns": -0.005, "tns": -0.1, "nvp": 25},
            "hold": {"wns": -0.001, "tns": -0.0, "nvp": 1},
        },
        "design_statistics": {"tran": 2, "cap": 0, "fanout": 2, "tdrc": 4},
    }
    _write(feature / SECOND / "qor_summary.json", other)
    _write(
        feature / SECOND / "timing_paths.json",
        _paths(SECOND, _path("out2", "setup", -0.005), _path("short", "hold", -0.001)),
    )

    files = {p: p.read_bytes() for p in ws.path.rglob("*") if p.is_file()}
    report = analyze_timing(ws)
    assert report["status"] == "available"
    assert ws.issues == [] and ws.unchanged()
    assert {p: p.read_bytes() for p in ws.path.rglob("*") if p.is_file()} == files
    assert report["coverage"] == {
        "expected": 2,
        "loaded": 2,
        "missing": [],
        "invalid": [],
        "truncated": False,
    }
    assert report["setup"] == {
        "wnsNs": -0.008,
        "wnsCorner": FIRST,
        "tnsNs": -0.1,
        "tnsCorner": SECOND,
        "nvp": 26,
    }
    assert report["hold"] == {
        "wnsNs": -0.001,
        "wnsCorner": SECOND,
        "tnsNs": 0.0,
        "tnsCorner": FIRST,
        "nvp": 1,
    }
    assert report["drv"] == {
        "transition": 6,
        "capacitance": 8,
        "fanout": 2,
        "worstTdrc": 12,
        "worstCorner": FIRST,
    }
    assert report["constraints"] == {
        "status": "available",
        "targetFrequencyMHz": 123.4,
        "sdcSha256": DIGEST,
    }
    assert report["paths"][0] == {
        "id": "output",
        "corner": FIRST,
        "analysisType": "setup",
        "checkType": "setup",
        "pathGroup": "core",
        "startPoint": "u/core:Q",
        "endPoint": "data[0]",
        "launchClock": "clock",
        "captureClock": "budget",
        "kind": "output",
        "slackNs": -0.007923,
        "arrivalNs": 2.007923,
        "requiredNs": 2.0,
        "cpprNs": 0,
        "clockDeltaNs": -0.15,
        "cellDelayNs": 1.2,
        "netDelayNs": 0.5,
        "dominantStage": {
            "kind": "cell_arc",
            "instance": "u/core",
            "pin": "u/core:Q",
            "cell": "flop",
            "delayNs": 1.2,
        },
    }
    preview = report["pathPreview"]
    assert preview["uniqueViolatingEndpoints"] == preview["uniqueEndpoints"] == 1
    assert preview["total"] == preview["returned"] == 4
    assert preview["sourceLimited"] and not preview["truncated"]
    assert preview["groups"][0] == {
        "analysisType": "setup",
        "pathGroup": "core",
        "launchClock": "clock",
        "captureClock": "budget",
        "count": 2,
        "uniqueEndpoints": 1,
        "worstSlackNs": -0.007923,
        "worstCorner": FIRST,
    }
    assert report["reviewActions"] == [
        "inspect_clock_pair",
        "inspect_drv_loads",
        "inspect_hold_tradeoff",
        "inspect_output_delay",
        "trace_cell_delay",
    ]


@pytest.mark.parametrize("source", ["missing", "damaged", "wrong_unit", "symlink"])
def test_missing_corners_cannot_imply_zero(ws: Workspace, source: str):
    root = ws.path / FEATURE
    _write(root / "sta.step.json", _feature([FIRST, SECOND]))
    dest = root / SECOND / "qor_summary.json"
    dest.parent.mkdir(parents=True)
    invalid = source in ("damaged", "wrong_unit")
    if source == "damaged":
        dest.write_text("{")
    elif source == "wrong_unit":
        _write(dest, {"time_unit": "ps", **_summary()})
    elif source == "symlink":
        dest.symlink_to(root / FIRST / dest.name)
    report = analyze_timing(ws)
    assert report["status"] == "partial"
    assert report["coverage"] == {
        "expected": 2,
        "loaded": 1,
        "truncated": False,
        "missing": [] if invalid else [SECOND],
        "invalid": [SECOND] if invalid else [],
    }
    assert report["setup"]["wnsNs"] == -0.008
    assert report["setup"]["nvp"] is report["hold"]["nvp"] is None
    assert report["drv"]["transition"] is None
    assert report["pathPreview"]["missingCorners"] == [SECOND]
    assert {"verify_corners", "verify_path_coverage"} <= set(report["reviewActions"])


@pytest.mark.parametrize("value", [None, False, -1, 1.5, 2**53])
def test_invalid_drv_leaves_other_counters_usable(ws: Workspace, value):
    summary = _summary()
    summary["design_statistics"]["cap"] = value
    _write(ws.path / FEATURE / FIRST / "qor_summary.json", summary)
    report = analyze_timing(ws)
    assert report["status"] == "partial"
    assert report["drv"] == {
        "transition": 4,
        "capacitance": None,
        "fanout": 0,
        "worstTdrc": 12,
        "worstCorner": FIRST,
    }


def test_empty_unsafe_and_truncated_scenarios_are_never_complete(ws: Workspace):
    file = ws.path / FEATURE / "sta.step.json"
    _write(file, _feature([]))
    empty = analyze_timing(ws)
    assert empty["status"] == "missing"
    assert empty["coverage"]["expected"] == 0 and empty["hold"]["nvp"] is None
    _write(file, _feature([FIRST, "../../forbidden", "/private/file", FIRST]))
    unsafe = analyze_timing(ws)
    assert unsafe["status"] == "conflict" and "forbidden" not in json.dumps(unsafe)
    assert unsafe["setup"]["nvp"] is None
    _write(file, _feature([FIRST] + [f"mode_{i}/rc" for i in range(MAX_CORNERS)]))
    capped = analyze_timing(ws)
    assert capped["coverage"]["truncated"] and capped["coverage"]["loaded"] == 1
    assert capped["hold"]["nvp"] is None


def test_metadata_legacy_corner_list_remains_observational(ws: Workspace):
    data = _feature([FIRST])
    data["sta"] = {"loaded_corners": [FIRST]}
    _write(ws.path / FEATURE / "sta.step.json", data)
    report = analyze_timing(ws)
    assert report["status"] == "partial"
    assert report["coverage"]["expected"] is report["setup"]["nvp"] is None
    assert report["setup"]["wnsNs"] == -0.008


@pytest.mark.parametrize("source", ["head", "run", "age"])
def test_uncommitted_generations_never_supply_paths(ws: Workspace, source: str):
    if source == "head":
        _write(ws.path / STA / ".generations/head.json", {"active_generation_id": "other"})
    elif source == "run":
        _write(ws.path / FEATURE / "sta.step.json", {"run": {"state": "Incomplete"}})
    else:
        _write(ws.path / STA / "req.json", {"attempt_id": "sample"})
        os.utime(ws.path / FEATURE / "sta.step.json", (1, 1))
    report = analyze_timing(ws)
    assert report["status"] == "stale"
    assert report["paths"] == report["corners"] == report["reviewActions"] == []


@pytest.mark.parametrize("state", ["Unstart", "Skipped"])
def test_not_requested_sta_is_separate_from_missing_artifacts(ws: Workspace, state: str):
    ws.steps[0]["state"] = state
    report = analyze_timing(ws)
    assert report["status"] == "not_run" and report["coverage"]["expected"] is None
    assert report["paths"] == report["reviewActions"] == []


@pytest.mark.parametrize(
    "fault", ["different_sdc", "frequency", "wrong_unit", "missing", "invalid"]
)
def test_sdc_provenance(ws: Workspace, fault: str):
    metric = {"id": "sta_target_frequency_mhz", "unit": "MHz", "value": 123.4}
    context = {"sdc_sha256": DIGEST, "sdc_size_bytes": 11}
    if fault == "different_sdc":
        context["sdc_sha256"] = "f" * 64
    elif fault == "frequency":
        metric["value"] = 125
    elif fault == "wrong_unit":
        metric["unit"] = "Hz"
    else:
        feature = _feature([FIRST])
        sdc = feature["constraints"]["sdc"]
        if fault == "missing":
            sdc.clear()
        else:
            sdc["target_frequency_mhz"] = True
        _write(ws.path / FEATURE / "sta.step.json", feature)
    _write(
        ws.path / STA / "analysis/qor_metrics.json",
        {"context": {"timing_constraints": context}, "metrics": [metric]},
    )
    report = analyze_timing(ws)
    assert report["constraints"]["status"] == (
        fault if fault in ("missing", "invalid") else "conflict"
    )
    assert "inspect_sdc" in report["reviewActions"]
    assert report["setup"]["nvp"] == 1


@pytest.mark.parametrize("fault", ["metric", "unit", "signoff", "path"])
def test_conflicting_evidence_is_not_silently_resolved(ws: Workspace, fault: str):
    if fault in ("metric", "unit"):
        metric = {"id": "sta_setup_wns", "unit": "ns", "value": 0}
        if fault == "unit":
            metric.update({"unit": "ps", "value": -0.008})
        _write(ws.path / STA / "analysis/qor_metrics.json", {"metrics": [metric]})
    elif fault == "signoff":
        feature = _feature([FIRST])
        feature["sta"]["signoff_metrics"]["setup"] = {"violation_count": 0}
        _write(ws.path / FEATURE / "sta.step.json", feature)
    else:
        summary = _summary()
        summary["summary"]["setup"] = {"wns": 0, "tns": 0, "nvp": 0}
        _write(ws.path / FEATURE / FIRST / "qor_summary.json", summary)
    report = analyze_timing(ws)
    assert report["status"] == "conflict"
    assert report["paths"][0]["slackNs"] == -0.007923
    assert report["setup"]["wnsNs"] == (0 if fault == "path" else -0.008)
    assert any(item["code"].endswith("_conflict") for item in ws.issues)


def test_preview_is_bounded_keeps_both_checks_and_stable_after_reordering(ws: Workspace):
    examples = [
        {**_path(str(i), "setup", -0.008 / (i + 1)), "path_group": f"grp{i}"}
        for i in range(MAX_GROUPS + 1)
    ]
    examples.append(_path("hold", "hold", 0.15))
    filename = ws.path / FEATURE / FIRST / "timing_paths.json"
    _write(filename, _paths(FIRST, *examples))
    report = analyze_timing(ws)
    _write(filename, _paths(FIRST, *reversed(examples)))
    assert report == analyze_timing(ws)
    counts = report["pathPreview"]
    assert counts["total"] == len(examples)
    assert len(counts["groups"]) == MAX_GROUPS and counts["groupsTruncated"]
    assert counts["truncated"] and counts["returned"] == len(report["paths"]) == MAX_PATHS
    assert {path["analysisType"] for path in report["paths"]} == {"setup", "hold"}
    assert report["setup"]["nvp"] == 1


@pytest.mark.parametrize("fault", ["oversize", "bad_scope", "bad_schema", "unsafe", "nonfinite"])
def test_unusable_preview_does_not_hide_summary(ws: Workspace, fault: str):
    filename = ws.path / FEATURE / FIRST / "timing_paths.json"
    sample = _path("bad", "setup", -0.1)
    raw = _paths(FIRST, sample)
    if fault == "oversize":
        raw["padding"] = "." * MAX_PATH_BYTES
    elif fault == "bad_scope":
        raw["corner"] = SECOND
    elif fault == "bad_schema":
        raw["schema_version"] = True
    elif fault == "unsafe":
        sample["end_point"] = "data=file:///tmp/secret"
    else:
        sample["slack_ns"] = float("-inf")
    _write(filename, raw)
    report = analyze_timing(ws)
    assert report["setup"]["nvp"] == 1 and report["paths"] == []
    assert report["pathPreview"]["missingCorners"] == [FIRST]
    assert report["status"] == "partial" and "verify_path_coverage" in report["reviewActions"]
    assert "secret" not in json.dumps(report, allow_nan=False)


def test_io_uses_endpoint_instances_not_port_names(ws: Workspace):
    sample = _path("input", "setup", -0.008)
    sample["start_point"] = "port"
    sample["stages"][0] = {"pin": "port", "instance": "", "kind": "point"}
    sample["stages"][-1]["instance"] = "u/sink"
    sample["check_type"] = "recovery"
    sample["stages"][1]["incremental_delay_ns"] = None
    _write(ws.path / FEATURE / FIRST / "timing_paths.json", _paths(FIRST, sample))
    report = analyze_timing(ws)
    (path,) = report["paths"]
    assert path["kind"] == "input" and path["cellDelayNs"] is None
    assert {"inspect_input_delay", "inspect_recovery_removal", "inspect_net_delay"} <= set(
        report["reviewActions"]
    )


@pytest.fixture
def reference(ws: Workspace) -> Workspace:
    other = ws.path / "peer"
    for part in ("home", STA):
        shutil.copytree(ws.path / part, other / part)
    return Workspace(other, "baseline", {}, {})


def test_path_deltas_require_matching_arcs_for_delay_attribution(
    ws: Workspace, reference: Workspace
):
    current = _path("id_new", "setup", -0.008)
    before = _path("id_old", "setup", -0.01)
    for path in (current, before):
        for stage in path["stages"]:
            stage["transition"] = "rise"
    before["stages"][1]["incremental_delay_ns"] = 1.22
    before["stages"][2]["incremental_delay_ns"] = 0.49
    before["launch_clock_network_delay_ns"] = 0.12
    before["cppr_ns"] = 0.001
    summary = _summary()
    summary["summary"]["setup"]["wns"] = -0.01
    _write(reference.path / FEATURE / FIRST / "qor_summary.json", summary)
    relative = FEATURE / FIRST / "timing_paths.json"
    _write(ws.path / relative, _paths(FIRST, current))
    _write(reference.path / relative, _paths(FIRST, before))
    assert "comparison" not in analyze_timing(ws)
    result = analyze_timing(ws, reference=reference)["comparison"]
    assert ws.unchanged() and reference.unchanged()
    assert result == {
        "status": "available",
        "currentSamples": 1,
        "baselineSamples": 1,
        "matched": 1,
        "ambiguous": 0,
        "unmatched": 0,
        "truncated": False,
        "paths": [
            {
                "currentId": "id_new",
                "baselineId": "id_old",
                "corner": FIRST,
                "analysisType": "setup",
                "relation": "same_arcs",
                "baselineSlackNs": -0.01,
                "currentSlackNs": -0.008,
                "deltaNs": pytest.approx(0.002),
                "arrivalDeltaNs": pytest.approx(-0.002),
                "requiredDeltaNs": 0,
                "cellDeltaNs": pytest.approx(-0.02),
                "netDeltaNs": pytest.approx(0.01),
                "clockDeltaNs": pytest.approx(-0.03),
                "cpprDeltaNs": -0.001,
            }
        ],
    }

    before["stages"][1]["transition"] = "fall"
    _write(reference.path / relative, _paths(FIRST, before))
    paired = analyze_timing(ws, reference=reference)["comparison"]
    (delta,) = paired["paths"]
    assert delta["relation"] == "same_endpoints" and delta["deltaNs"] == pytest.approx(0.002)
    assert delta["cellDeltaNs"] is delta["netDeltaNs"] is None


@pytest.mark.parametrize(
    "mismatch",
    [
        "mode",
        "launch_clock",
        "capture_clock",
        "path_group",
        "check_type",
        "start_point",
        "end_point",
    ],
)
def test_shared_path_id_does_not_bypass_scope(ws: Workspace, reference: Workspace, mismatch: str):
    before = _path("output", "setup", -0.008)
    before[mismatch] = "other"
    _write(reference.path / FEATURE / FIRST / "timing_paths.json", _paths(FIRST, before))
    result = analyze_timing(ws, reference=reference)["comparison"]
    assert result["matched"] == 0 and result["unmatched"] == 2 and not result["paths"]


def test_competing_samples_are_ambiguous(ws: Workspace, reference: Workspace):
    examples = [_path(name, "setup", -0.008) for name in ("one", "two")]
    _write(reference.path / FEATURE / FIRST / "timing_paths.json", _paths(FIRST, *examples))
    assert analyze_timing(ws, reference=reference)["comparison"] == {
        "status": "available",
        "currentSamples": 2,
        "baselineSamples": 2,
        "matched": 0,
        "ambiguous": 1,
        "unmatched": 1,
        "truncated": False,
        "paths": [],
    }


def test_comparison_keeps_worst_checks_and_visible_matches(ws: Workspace, reference: Workspace):
    examples = [
        {**_path(str(i), "setup", -0.008 / (i + 1)), "path_group": f"grp{i}"}
        for i in range(MAX_PATHS + 1)
    ]
    examples += [_path("hold", "hold", 0.15), _path("peer", "setup", 0.2)]
    _write(ws.path / FEATURE / FIRST / "timing_paths.json", _paths(FIRST, *examples))
    paired = analyze_timing(ws, reference=reference)
    assert paired["comparison"]["matched"] == 2
    assert {p["currentId"] for p in paired["comparison"]["paths"]} == {"hold", "peer"}
    assert {"0", "hold", "peer"} <= {p["id"] for p in paired["paths"]}
    assert len(paired["paths"]) == paired["pathPreview"]["returned"] == MAX_PATHS


def test_different_sdc_preserves_current_evidence_only(ws: Workspace, reference: Workspace):
    data = _feature([FIRST])
    data["constraints"]["sdc"]["sha256"] = "b" * 64
    _write(reference.path / FEATURE / "sta.step.json", data)
    plain = analyze_timing(ws)
    paired = analyze_timing(ws, reference=reference)
    result = paired.pop("comparison")
    assert paired == plain
    assert result["status"] == "unavailable" and result["paths"] == []


@pytest.mark.parametrize("fault", ["corner", "count", "setup_pass", "drv_pass", "availability"])
def test_aggregate_claim_must_agree_with_measured_corners(ws: Workspace, fault: str):
    feature = _feature([FIRST])
    signoff = feature["sta"]["signoff_metrics"]
    if fault == "corner":
        signoff["setup"] = {"worst_wns_corner": SECOND}
    elif fault == "count":
        feature["sta"]["setup_violation_count"] = 0
    elif fault == "setup_pass":
        signoff["setup"] = {"status": "pass"}
    elif fault == "drv_pass":
        signoff["drv"] = {"status": "pass"}
    else:
        signoff["coverage"]["available_count"] = 0
    _write(ws.path / FEATURE / "sta.step.json", feature)
    report = analyze_timing(ws)
    assert report["status"] == "conflict"
    assert {"code": "sta_metric_conflict", "step": "sta", "source": "sta.step"} in ws.issues
    assert report["setup"]["nvp"] == 1


def test_transport_count_limits_preserve_single_corner_observations(ws: Workspace):
    _write(ws.path / FEATURE / "sta.step.json", _feature([FIRST, SECOND]))
    for name in (FIRST, SECOND):
        raw = _summary()
        raw["design_statistics"]["cap"] = 2**52
        _write(ws.path / FEATURE / name / "qor_summary.json", raw)
        _write(
            ws.path / FEATURE / name / "timing_paths.json",
            _paths(name, _path("peer", "setup", -0.008)),
        )
    report = analyze_timing(ws)
    assert report["status"] == "partial"
    assert report["drv"]["capacitance"] is None
    assert [row["capacitance"] for row in report["corners"]] == [2**52, 2**52]


def test_ambiguous_native_references_cannot_be_sent_to_a_viewer(ws: Workspace):
    aliases = [_path("duplicate", "setup", number) for number in (-0.008, -0.005)]
    valid = _path("usable", "hold", 0.15)
    _write(ws.path / FEATURE / FIRST / "timing_paths.json", _paths(FIRST, *aliases, valid))
    report = analyze_timing(ws)
    assert [path["id"] for path in report["paths"]] == ["usable"]
    assert report["status"] == "partial" and report["pathPreview"]["truncated"]


def test_unrecognized_slack_unit_preserves_independent_hold_data(ws: Workspace):
    summary = _summary()
    summary["summary"]["setup"]["unit"] = "unknown"
    _write(ws.path / FEATURE / FIRST / "qor_summary.json", summary)
    report = analyze_timing(ws)
    assert report["status"] == "partial"
    assert report["setup"]["wnsNs"] is None
    assert report["hold"]["wnsNs"] == 0.15


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("ok", "available"),
        ("missing", "missing"),
        ("gap", "partial"),
        ("metric", "conflict"),
        ("gate", "conflict"),
        ("sdc", "conflict"),
    ],
)
def test_history_checks_aggregate_evidence_without_reading_paths(
    ws: Workspace, reference: Workspace, monkeypatch, source: str, expected: str
):
    analysis = ws.path / STA / "analysis"
    if source == "missing":
        (ws.path / FEATURE / FIRST / "qor_summary.json").unlink()
    if source == "gap":
        _write(ws.path / FEATURE / "sta.step.json", _feature([FIRST, SECOND]))
    if source == "metric":
        _write(
            analysis / "qor_metrics.json",
            {"metrics": [{"id": "sta_setup_wns", "value": 1, "unit": "ns"}]},
        )
    if source == "gate":
        _write(
            analysis / "qor_summary.json",
            {
                "schema_version": 4,
                "gates": [{"metrics": [{"id": "sta_setup_violation_count", "actual": 0}]}],
            },
        )
    if source == "sdc":
        _write(
            analysis / "qor_metrics.json",
            {"context": {"timing_constraints": {"sdc_sha256": "e" * 64}}},
        )
    detail = analyze_timing(ws)
    history = Workspace(ws.path, ws.workspace_id, {}, {})
    read = Workspace.read_bytes

    def check_read(self, path, **kwargs):
        assert self is history
        assert "timing_paths" not in str(path) and "timing_issues" not in str(path)
        return read(self, path, **kwargs)

    monkeypatch.setattr(Workspace, "read_bytes", check_read)
    summary = analyze_timing(history, summary_only=True, reference=reference)
    assert summary["status"] == expected
    assert summary["paths"] == summary["reviewActions"] == []
    assert "comparison" not in summary
    for key in ("status", "coverage", "setup", "hold", "drv", "constraints", "corners"):
        assert summary[key] == detail[key]
    assert all("path" not in item["code"] for item in history.issues)
    if source == "gate":
        assert {
            "code": "sta_metric_conflict",
            "step": "sta",
            "source": "qor_summary",
        } in history.issues
