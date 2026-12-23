"""Gate policy, requested-run scope and evidence must remain independent."""

import json

import pytest

from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.report import Query, quality_report
from chipcompiler.analysis.quality.scope import scope
from chipcompiler.data.config_params.capabilities import DIE_MODE


def _set_run(ws, names: list[str], failure=None):
    path = ws / "home/flow.json"
    flow = json.loads(path.read_text())
    if failure:
        flow["steps"][-1].update(state="Incomplete", failure=failure)
    else:
        flow["steps"][-1].update(state="Unstart")
    path.write_text(json.dumps(flow))
    snapshot = ws / "home/engineering-snapshot.json"
    doc = json.loads(snapshot.read_bytes())
    doc["flow"] = flow
    snapshot.write_text(json.dumps(doc))
    log = ws / "log"
    log.mkdir()
    event = {"run_id": flow["run_id"], "event": "run.started", "data": {"steps": names}}
    (log / f"{flow['run_id']}.events.jsonl").write_text(json.dumps(event) + "\n")


def _check(ws, items: list[dict]):
    (ws / "home/checklist.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "status": "blocked" if any(r.get("blocked") for r in items) else "attention",
                "checklist": items,
            }
        )
    )


def _gate(*, step="source", key="qor.sta.drv_clean", warn=True):
    return {
        "id": key.replace("qor.", "quality."),
        "step": step,
        "policy": "warn" if warn else "block",
        "state": "failed",
        "blocked": not warn,
        "source": {"gate_id": key},
    }


def _missing():
    return {
        "id": "artifact.delivery.final",
        "step": "delivery",
        "blocked": True,
        "state": "failed",
        "policy": "block",
    }


def test_explicit_requested_scope_ignores_out_of_scope_artifacts_and_warns(chip_project):
    root, add = chip_project
    ws = add(steps=("source", "delivery"))
    _set_run(ws, ["source"])
    _check(ws, [_gate(), _missing()])
    report = quality_report(root, Query("base"))
    assert report["states"] == {
        "execution": "completed",
        "gate": "warning",
        "evidence": "complete",
        "delivery": "not_requested",
        "eligibility": "review",
    }
    assert report["scope"]["endStep"] == "source"
    assert [(row["gate"], row["severity"]) for row in report["findings"]] == [
        ("qor.sta.drv_clean", "warning")
    ]


def test_gate_blocked_keeps_primary_failures_and_warnings_not_missing_dependents(chip_project):
    root, add = chip_project
    ws = add(steps=("source", "delivery"))
    _set_run(ws, ["source", "delivery"], {"kind": "gate_blocked", "cause_step": "source"})
    _check(ws, [_gate(), _gate(key="qor.sta.setup_closed", warn=False), _missing()])
    (ws / "result-source/analysis/qor_summary.json").write_text(
        json.dumps(
            {
                "schema_version": 4,
                "step": "source",
                "tool": "solver",
                "analysis_status": "valid",
                "gates": [
                    {
                        "id": "qor.sta.setup_closed",
                        "state": "failed",
                        "blocking": True,
                        "metrics": [
                            {"id": "sta_setup_tns", "actual": 0.0, "expected": 0, "operator": ">="},
                            {
                                "id": "sta_setup_wns",
                                "actual": -0.0003,
                                "expected": 0,
                                "operator": ">=",
                            },
                            {
                                "id": "sta_setup_violation_count",
                                "actual": 1,
                                "expected": 0,
                                "operator": "==",
                            },
                        ],
                    }
                ],
            }
        )
    )
    report = quality_report(root, Query("base"))
    assert report["states"]["execution"] == "gate_blocked"
    assert report["states"]["gate"] == "blocked"
    assert report["states"]["eligibility"] == "excluded"
    issues = [row for row in report["findings"] if row["code"] in ("quality_gate", "advisory")]
    assert [(r["gate"], r["value"], r["affectedSteps"]) for r in issues] == [
        ("qor.sta.setup_closed", -0.0003, ["delivery"]),
        ("qor.sta.drv_clean", None, []),
    ]
    assert not any(row["code"] == "artifact_missing" for row in report["findings"])


def test_input_overflow_does_not_publish_an_old_numeric_fix(chip_project):
    root, add = chip_project
    ws = add(steps=("source", "placement"))
    _set_run(
        ws,
        ["source", "placement"],
        {
            "kind": "input_error",
            "message": "/private/secret.v",
            "facts": {
                "classification": "UTILIZATION_OVERFLOW",
                "measuredUtilizationPct": 109,
                "limitPct": 93,
                "suggestedCoreUtil": 0.314159,
            },
        },
    )
    report = quality_report(root, Query("base"))
    first = report["findings"][0]
    assert report["states"]["execution"] == "failed"
    assert (first["value"], first["threshold"], first["action"]) == (109, 93, "inspect_geometry")
    assert "0.314159" not in json.dumps(report) and "secret.v" not in json.dumps(report)
    assert report["history"]["steps"][-1]["failed"] == 1
    assert report["history"]["steps"][-1]["elapsedSeconds"] is None


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("cancelled", "cancelled"),
        ("oom_killed", "resource_stopped"),
        ("input_error", "failed"),
        ("tool_crash", "failed"),
        ("gate_blocked", "gate_blocked"),
    ],
)
def test_failure_classes(chip_project, kind, expected):
    root, add = chip_project
    ws = add(steps=("start", "finish"))
    _set_run(ws, ["start", "finish"], {"kind": kind})
    plan, status = scope(Project(root).workspace("base"))
    assert (status, plan["failedStep"], plan["failureKind"]) == (expected, "finish", kind)


def test_unknown_endpoint_fails_closed_and_does_not_promote(chip_project):
    root, add = chip_project
    ws = add(steps=("abc", "foo@bar", "last"))
    _set_run(ws, ["abc", "missing"])
    report = quality_report(root, Query("base"))
    assert report["scope"]["source"] == "unknown"
    assert report["states"]["execution"] == "unknown"
    assert report["states"]["delivery"] == "unknown"
    assert report["states"]["eligibility"] != "candidate"


@pytest.mark.parametrize("mode", ["version", "tool", "conflict", "unit", "duplicate"])
def test_metric_contract_respects_sources_and_versions(chip_project, mode):
    root, add = chip_project
    ws = add()
    path = ws / "result-synthesis/analysis/qor_metrics.json"
    data = json.loads(path.read_bytes())
    metrics = data["metrics"]
    if mode == "version":
        data["schema_version"] += 1
    if mode == "tool":
        data["tool"] = "different"
    if mode == "unit":
        metrics[0]["unit"] = "mm^2"
    if mode in ("conflict", "duplicate"):
        metrics.append({**metrics[0], "value": 601 if mode == "conflict" else 600})
    path.write_text(json.dumps(data))
    report = quality_report(root, Query("base"))
    assert report["metrics"] == ({"die_area": 600} if mode == "duplicate" else {})
    if mode == "conflict":
        assert report["states"]["evidence"] == "conflict"


@pytest.mark.parametrize(
    "change",
    [
        {"status": "unavailable"},
        {"status": None},
        {"summary": {"passed": 10}},
        {"checklist": [None]},
        {"schema_version": 2},
        {"checklist": "unavailable"},
    ],
)
def test_malformed_checklist_cannot_authorize_release(chip_project, change):
    root, add = chip_project
    path = add() / "home/checklist.json"
    current = json.loads(path.read_text())
    path.write_text(json.dumps({**current, **change}))
    report = quality_report(root, Query("base"))
    assert report["states"]["gate"] == "unknown"
    assert report["states"]["eligibility"] != "candidate"
    assert report["states"]["evidence"] in ("partial", "conflict")


@pytest.mark.parametrize("place", ["first", "last", "snapshot"])
def test_repeated_gates_keep_blocker_even_if_another_source_passed(chip_project, place):
    root, add = chip_project
    ws = add()
    path = ws / "home/checklist.json"
    doc = json.loads(path.read_text())
    fail = {**doc["checklist"][0], "state": "failed", "blocked": True, "origin": "/private/log"}
    if place == "snapshot":
        path = ws / "home/engineering-snapshot.json"
        doc = json.loads(path.read_text())
        doc["checklist"] = {"items": [fail], "status": "blocked"}
    else:
        doc["checklist"].insert(int(place == "last"), fail)
        doc["status"] = "blocked"
    path.write_text(json.dumps(doc))
    report = quality_report(root, Query("base"))
    assert report["states"]["gate"] == "blocked"
    assert report["states"]["evidence"] == "conflict"
    assert report["states"]["eligibility"] == "excluded"
    assert len([row for row in report["findings"] if row["severity"] == "blocker"]) == 1
    assert "/private/log" not in json.dumps(report)


@pytest.mark.parametrize("inherited", [True, False])
def test_independent_failure_outside_requested_scope_still_blocks(chip_project, inherited):
    root, add = chip_project
    ws = add(steps=("source", "delivery"))
    _set_run(ws, ["source"])
    failed = _gate(step="prior@stage", warn=False)
    if inherited:
        failed["source"].update(inherited=True, workspace_id="parent")
    else:
        failed.update(category="quality_gate")
    _check(ws, [failed, _missing()])
    report = quality_report(root, Query("base"))
    assert report["states"]["execution"] == "completed"
    assert report["states"]["gate"] == "blocked"
    assert [row["step"] for row in report["findings"] if row["severity"] == "blocker"] == [
        "prior@stage"
    ]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("missing", "metrics_missing"),
        ("revision", "metric_revision_conflict"),
        ("count", "metric_count_conflict"),
        ("schema", "metric_invalid"),
        ("malformed", "metric_invalid"),
        ("boolean", "metric_source_conflict"),
        ("negative", "metric_invalid"),
        ("fraction", "metric_invalid"),
    ],
)
def test_metric_integrity_checks(chip_project, change, reason):
    root, add = chip_project
    folder = add() / "result-synthesis/analysis"
    summary = {
        "schema_version": 4,
        "step": "synthesis",
        "tool": "solver",
        "analysis_status": "valid",
        "analysis_revision": "test-1",
        "metric_count": 1,
        "gates": [],
    }
    path = folder / "qor_metrics.json"
    doc = json.loads(path.read_text())
    if change == "revision":
        doc["analysis_revision"] = "newer"
    elif change == "count":
        summary["metric_count"] = 2
    elif change == "schema":
        summary["schema_version"] = 400
    elif change == "boolean":
        doc["metrics"].insert(0, {**doc["metrics"][0], "value": False})
    elif change == "negative":
        doc["metrics"] = [{"id": "power_analysis_computed_total_uw", "value": -1, "unit": "uW"}]
    elif change == "fraction":
        doc["metrics"] = [{"id": "synthesis_cell_count", "value": 0.5, "unit": "count"}]
    path.write_text(json.dumps(doc))
    if change == "missing":
        path.unlink()
    if change == "malformed":
        path.write_text("{")
    (folder / "qor_summary.json").write_text(json.dumps(summary))
    report = quality_report(root, Query("base"))
    assert reason in {i["code"] for i in report["issues"]}
    assert report["states"]["evidence"] in ("partial", "conflict")
    if change in {"missing", "malformed", "boolean", "negative", "fraction"}:
        assert report["metrics"] == {}


def test_diagnosis_scopes_catalogued_settings_to_the_failure(chip_project):
    root, add = chip_project
    ws = add(steps=("pre_floorplan", "placement", "routing", "sta"))
    _set_run(ws, ["pre_floorplan", "placement", "routing"])
    _check(ws, [_gate(step="routing", key="qor.drc.clean", warn=False)])
    report = quality_report(root, Query("base"))
    geometry = next(r for r in report["findings"] if r["action"] == "inspect_geometry")
    assert set(geometry["relatedKeys"]) == {"route.bottom_layer", "route.top_layer"}
    assert not any("thread" in key for key in geometry["relatedKeys"])


@pytest.mark.parametrize("mode", ["die_util", "die_size", None])
def test_scoped_capacity_keys_come_from_schema_metadata(chip_project, mode):
    root, add = chip_project
    ws = add(steps=("pre_floorplan", "placement"))
    if mode is not None:
        # The fixture's generic solver does not read ECC's die-builder config.
        folder = ws / "result-pre_floorplan"
        for path in (folder / "state.json", folder / "analysis/qor_metrics.json"):
            document = json.loads(path.read_bytes())
            document["tool"] = "ecc"
            path.write_text(json.dumps(document))
        flow = ws / "home/flow.json"
        document = json.loads(flow.read_bytes())
        document["steps"][0]["tool"] = "ecc"
        flow.write_text(json.dumps(document))
        snapshot = ws / "home/engineering-snapshot.json"
        document = json.loads(snapshot.read_bytes())
        document["workspaceSpec"]["parameters"] = {DIE_MODE: mode}
        document["parameters"] = {"die": {"size": []}}
        snapshot.write_text(json.dumps(document))
        (folder / "params.json").write_text(
            json.dumps(
                {
                    "step": "pre_floorplan",
                    "tool": "ecc",
                    "parameters": [{"param": DIE_MODE, "value": mode}],
                    "config": {"floorplan": {"die_builder.mode": mode}},
                }
            )
        )
    _set_run(
        ws,
        ["pre_floorplan", "placement"],
        {
            "kind": "input_error",
            "facts": {"classification": "UTILIZATION_OVERFLOW"},
        },
    )
    report = quality_report(root, Query("base"))
    keys = report["findings"][0]["relatedKeys"]
    assert "placement:place.target_density" in keys
    assert ("floorplan.core_util" in keys) == (mode == "die_util")
    assert not any(key.startswith(("route.", "timing_opt.")) for key in keys)
