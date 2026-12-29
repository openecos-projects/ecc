"""Counterfactual checks for independent goals, measurements and eligibility."""

import copy
import json

import pytest

from chipcompiler.analysis.quality.comparison import compare, fingerprint

_SETUP = "sta_setup_wns"
_HOLD = "sta_hold_wns"
_KNOB = "timing_opt.hold_margin"
_POWER = "power_analysis_computed_total_uw"


@pytest.fixture
def trial(archive):
    def make(name, *, setup=0.22, hold=0.12, knob=0.1, area=1600, power=90):
        ws = archive(name)
        return {
            "workspaceId": name,
            "workspaceRevision": ws.revision,
            "fingerprint": fingerprint(ws),
            "metrics": {_SETUP: setup, _HOLD: hold, "die_area": area, _POWER: power},
            "parameters": {_KNOB: knob, "place.num_threads": 4},
            "parametersComplete": True,
            "states": {
                "execution": "completed",
                "gate": "passed",
                "evidence": "complete",
                "delivery": "ready",
                "eligibility": "candidate",
            },
        }

    return make


def _compare(current, others, *, goals=(_SETUP,), limits=(), before=None):
    return compare(
        current, others, baseline_id=before, objectives=list(goals), constraints=list(limits)
    )


def _bound(limit, metric=_HOLD, operator=">=", unit="ns"):
    return {"metric": metric, "operator": operator, "value": limit, "unit": unit}


def test_tradeoff_reverses_only_when_the_user_guard_changes(trial):
    safe = trial("safe", setup=0.124, hold=0.088, knob=0.1)
    fast = trial("fast", setup=0.162, hold=0.044, knob=0.05)
    safe["fingerprint"]["corners"][_SETUP] = "cold_m10/rc1"
    frozen = copy.deepcopy([safe, fast])
    relaxed = _compare(safe, [fast], limits=[_bound(0)], before="fast")
    tight = _compare(safe, [fast], limits=[_bound(0.08)], before="fast")
    assert [safe, fast] == frozen
    assert relaxed["dataDigest"] == tight["dataDigest"]
    assert relaxed["policyDigest"] != tight["policyDigest"]
    assert relaxed["match"] == "verified"
    assert relaxed["parameterChanges"] == [{"key": _KNOB, "baseline": 0.05, "current": 0.1}]
    assert relaxed["parameterChangeCount"] == 1
    assert [p["pareto"] for p in relaxed["points"]] == [False, True]
    assert [p["pareto"] for p in tight["points"]] == [True, False]
    assert tight["points"][1]["margins"] == [pytest.approx(-0.036)]
    loss = next(row for row in relaxed["deltas"] if row["metric"] == _SETUP)
    assert loss == {
        "metric": _SETUP,
        "unit": "ns",
        "baseline": 0.162,
        "current": 0.124,
        "delta": pytest.approx(-0.038),
        "trend": "regressed",
        "baselineCorner": "hot_100/rc2",
        "currentCorner": "cold_m10/rc1",
    }
    (proposal,) = relaxed["experiments"]
    assert proposal == {
        "workspaceId": "fast",
        "key": _KNOB,
        "from": 0.1,
        "to": 0.05,
        "type": "verify",
        "improved": [_SETUP],
        "regressed": [_HOLD],
        "repeats": 1,
        "conflicts": 0,
        "checks": [
            "verify_inputs",
            "verify_builds",
            "repeat_baseline",
            "isolate_parameter",
            "remeasure_objectives",
            "recheck_constraints",
            "full_flow_signoff",
        ],
    }
    assert tight["experiments"] == []
    reverse = _compare(fast, [safe], limits=[_bound(0.08)])
    assert reverse["experiments"][0]["to"] == 0.1
    assert reverse["experiments"][0]["regressed"] == [_SETUP]


def test_an_observation_remains_a_replay_even_on_the_frontier(trial):
    base, peer = trial("base"), trial("other", setup=0.3, knob=0.06)
    for sample in (base, peer):
        sample["fingerprint"]["incomplete"] = ["tools", "pdk", "activity"]
    result = _compare(base, [peer], before="other")
    assert [p["status"] for p in result["points"]] == ["observation", "observation"]
    assert result["nextAction"] == "replay_observation"
    assert result["experiments"][0]["type"] == "replay"
    assert result["experiments"][0]["repeats"] == 1
    assert result["reasons"] == ["activity_incomplete", "pdk_incomplete", "tools_incomplete"]


def test_no_unconditional_winner_and_no_implicit_baseline(trial):
    current = trial("current")
    sample = trial("peer", setup=1, knob=0.03)
    result = _compare(current, [sample], goals=[])
    assert result["baselineId"] is None and result["match"] == "none"
    assert result["deltas"] == result["experiments"] == []
    assert result["nextAction"] == "select_objectives"
    assert not any(point["pareto"] for point in result["points"])
    single = _compare(current, [])
    assert single["points"][0]["status"] == "observation"
    assert not single["points"][0]["pareto"]
    assert single["nextAction"] == "run_control"
    impossible = _compare(current, [sample], limits=[_bound(5)])
    assert impossible["nextAction"] == "inspect_constraints"
    assert not any(point["pareto"] for point in impossible["points"])
    assert not impossible["experiments"]


def test_rank_within_evidence_tier_and_keep_ties(trial):
    base, tie = trial("base"), trial("tie")
    small = trial("small", area=1000, power=100)
    dominated = trial("worse", area=2000, power=110)
    stage = trial("stage", area=900, power=55)
    stage["states"].update(eligibility="review", delivery="not_requested")
    incomplete = trial("incomplete", area=700, power=33)
    incomplete["states"].update(evidence="partial")
    peers = [small, dominated, tie, stage, incomplete]
    result = _compare(base, peers, goals=[_POWER, "die_area", _HOLD])
    assert _compare(base, reversed(peers), goals=[_POWER, "die_area", _HOLD]) == result
    assert {p["workspaceId"]: (p["status"], p["pareto"]) for p in result["points"]} == {
        "base": ("candidate", True),
        "tie": ("candidate", True),
        "small": ("candidate", True),
        "worse": ("candidate", False),
        "stage": ("screen", True),
        "incomplete": ("observation", True),
    }


@pytest.mark.parametrize("bad", [None, True, float("inf"), float("nan"), 10**400])
def test_missing_or_nonfinite_is_not_a_zero_margin(trial, bad):
    base, other = trial("ok", hold=-0.0), trial("bad", hold=bad, setup=3, knob=0.7)
    result = _compare(base, [other], limits=[_bound(0)], before="bad")
    assert result["points"][0]["margins"] == [0.0]
    assert result["points"][1]["margins"] == [None]
    assert "measurement_missing" in result["points"][1]["reasons"]
    assert result["points"][1]["status"] == "excluded"
    assert not result["experiments"]
    json.dumps(result, allow_nan=False)


def test_sign_and_explicit_upper_guard_are_evaluated_before_rounding(trial):
    base, other = trial("base", hold=-1e-12), trial("other", power=90.00001)
    result = _compare(base, [other], limits=[_bound(0), _bound(90, _POWER, "<=", "uW")])
    assert [p["margins"] for p in result["points"]] == [[-1e-12, 0.0], [0.12, pytest.approx(-1e-5)]]
    assert all(p["status"] == "excluded" for p in result["points"])


def test_missing_or_unequal_identity_preserves_facts_only(trial):
    current = trial("now")
    other = trial("last", setup=0.73, knob=0.04)
    other["fingerprint"]["axes"]["tools"] = "f" * 64
    result = _compare(current, [other], before="last")
    assert result["reasons"] == ["tools_changed"]
    assert result["nextAction"] == "review_provenance"
    assert not result["experiments"]
    assert result["points"][1]["metrics"][_SETUP] == 0.73
    assert all(row["delta"] is None and row["trend"] == "unknown" for row in result["deltas"])
    del other["fingerprint"]["axes"]["inputs"]
    other["fingerprint"]["axes"]["tools"] = current["fingerprint"]["axes"]["tools"]
    assert _compare(current, [other], before="last")["match"] == "insufficient"


def test_confounded_unpaired_and_redacted_values_are_never_suggested(trial):
    base = trial("current")
    multiple = trial("many", setup=0.5, knob=0.11)
    multiple["parameters"].update({"place.num_threads": 8})
    missing = trial("missing", setup=0.42)
    del missing["parameters"][_KNOB]
    unknown = trial("unknown", setup=0.45, knob=0.2)
    unknown["parametersComplete"] = False
    hidden = trial("hidden", setup=1, knob="/private/file")
    opaque = trial("opaque", setup=0.9, knob="sha256:" + "0" * 64)
    result = _compare(base, [multiple, missing, hidden, opaque, unknown], before="hidden")
    assert not result["experiments"]
    assert "/private/file" not in json.dumps(result)
    assert "sha256:" not in json.dumps(result)
    assert result["parameterChanges"] == [{"key": _KNOB, "baseline": None, "current": 0.1}]
    assert {p["workspaceId"]: p["parameterChanges"] for p in result["points"]} == {
        "current": 0,
        "many": 2,
        "missing": None,
        "hidden": 1,
        "opaque": 1,
        "unknown": None,
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_unrun_steps_are_not_parameter_edits_or_single_edit_evidence(trial, reverse):
    full = trial("harden")
    full["parameters"]["emir.allow_unmapped_pg_pins"] = False
    full["parameters"]["emir.technology_file_path"] = "sha256:" + "e" * 64
    partial = trial("sta", setup=0.6, knob=0.05)
    current, peer = (full, partial) if reverse else (partial, full)
    result = _compare(current, [peer], before=peer["workspaceId"])
    assert result["parameterChangeCount"] == 1
    assert [change["key"] for change in result["parameterChanges"]] == [_KNOB]
    assert "parameter_evidence_incomplete" in result["reasons"]
    assert result["points"][1]["parameterChanges"] is None
    assert result["points"][1]["status"] == "observation"
    assert not result["experiments"]


def test_repeats_exclude_cloned_measurements_and_keep_counterevidence(trial):
    base, good = trial("base"), trial("one", setup=0.7, knob=0.03)
    clone = copy.deepcopy(good)
    clone["workspaceId"] = "same"
    negative = trial("two", setup=0.1, knob=0.03)
    failure = trial("three", setup=0.8, knob=0.03)
    failure["states"]["execution"] = "failed"
    result = _compare(base, [clone, failure, good, negative])
    (proposal,) = result["experiments"]
    assert proposal["workspaceId"] == "one"
    assert proposal["repeats"] == 3 and proposal["conflicts"] == 2
    assert proposal["type"] == "replay"
    duplicate = next(p for p in result["points"] if p["workspaceId"] == "same")
    assert "repeated_measurement" in duplicate["reasons"]
    assert not duplicate["pareto"]


@pytest.mark.parametrize(
    "replacement",
    [
        {"execution": "failed"},
        {"execution": "running"},
        {"execution": "resource_stopped"},
        {"execution": "partial"},
        {"gate": "blocked"},
        {"delivery": "blocked"},
        {"evidence": "conflict"},
        {"eligibility": "excluded"},
    ],
)
def test_failed_and_contradictory_results_never_outrank_a_clean_run(trial, replacement):
    base, bad = trial("current"), trial("failed", setup=1, knob=0.15)
    bad["states"].update(replacement)
    result = _compare(base, [bad])
    assert result["points"][1]["status"] == "excluded"
    assert not result["points"][1]["pareto"] and not result["experiments"]


@pytest.mark.parametrize(
    "options",
    [
        {"before": "absent"},
        {"before": "current"},
        {"goals": ["unknown"]},
        {"goals": [_SETUP, _HOLD, _POWER, "die_area"]},
        {"goals": [_HOLD, _HOLD]},
        {"goals": ["core_utilization"]},
        {"limits": [_bound(limit=True)]},
        {"limits": [_bound(float("nan"))]},
        {"limits": [_bound(0.1, unit="uW")]},
        {"limits": [_bound(0.1, operator=">")]},
        {"limits": [_bound(0.1), _bound(0.2)]},
        {"limits": [{**_bound(0.1), "flag": True}]},
    ],
)
def test_invalid_comparison_rejected_without_fallback(trial, options):
    with pytest.raises(ValueError):
        _compare(trial("current"), [], **options)


def test_step_identity_prevents_partial_fork_double_counting(trial):
    base = trial("base")
    branch = trial("fork", setup=2, knob=0.07)
    for item in (base, branch):
        item["fingerprint"]["metricProofs"][_SETUP] = "d" * 64
    assert base["fingerprint"]["proof"] != branch["fingerprint"]["proof"]
    result = _compare(base, [branch])
    assert "repeated_measurement" in result["points"][1]["reasons"]
    assert not result["experiments"]
    assert not any(p["pareto"] for p in result["points"])


def test_unqualified_ir_readings_are_raw_values_only(trial):
    current, peer = trial("old"), trial("new", setup=1, knob=0.08)
    key = "emir_ir_drop_ratio"
    for row, measured in ((current, 0.4), (peer, 0.12)):
        row["metrics"][key] = measured
        row["fingerprint"]["unqualified"][key] = "emir_synthetic"
    result = _compare(current, [peer], before="new")
    assert key not in result["experiments"][0]["improved"]
    assert "emir_synthetic" in result["reasons"]
    reading = next(row for row in result["deltas"] if row["metric"] == key)
    assert reading["baseline"] == 0.12 and reading["current"] == 0.4
    assert reading["delta"] is None and reading["trend"] == "unknown"
    guarded = _compare(current, [peer], limits=[_bound(0.5, key, "<=", "ratio")])
    assert all(p["margins"] == [None] for p in guarded["points"])
    assert not guarded["experiments"]


def test_failed_execution_does_not_invent_a_quality_failure(trial):
    failed = trial("failed")
    failed["states"].update(execution="failed", gate="unknown", delivery="blocked")
    (point,) = _compare(failed, [])["points"]
    assert "delivery_blocked" in point["reasons"]
    assert "gate_blocked" not in point["reasons"]


@pytest.mark.parametrize("source,revision", [("other_step/all", "v1"), ("sta/all", "v2")])
def test_changed_metric_scope_or_revision_invalidates_only_that_measurement(
    trial, archive, source, revision
):
    base, candidate = trial("base"), trial("peer", setup=1, knob=0.08)
    base["fingerprint"] = fingerprint(
        archive("first"), revisions={"sta": "v1"}, metric_sources={_SETUP: "sta/all"}
    )
    candidate["fingerprint"] = fingerprint(
        archive("second"),
        revisions={source.partition("/")[0]: revision},
        metric_sources={_SETUP: source},
    )
    result = _compare(base, [candidate], before="peer")
    values = {r["metric"]: r["delta"] for r in result["deltas"]}
    assert values[_SETUP] is None and values["die_area"] == 0
    assert "metric_context_changed" in result["points"][1]["reasons"]
    assert not result["experiments"] and not result["points"][1]["pareto"]


def test_isolated_improvement_survives_a_more_efficient_but_confounded_point(trial):
    base = trial("base")
    isolated = trial("solo", setup=0.31, knob=0.06)
    confounded = trial("bundle", setup=0.55, knob=0.04)
    confounded["parameters"]["place.num_threads"] = 6
    result = _compare(base, [isolated, confounded])
    assert [p["workspaceId"] for p in result["points"] if p["pareto"]] == ["bundle"]
    assert [p["workspaceId"] for p in result["experiments"]] == ["solo"]


def test_an_unmeasured_current_target_does_not_mask_peer_facts(trial):
    current = trial("pending")
    current["states"].update(execution="partial")
    current["metrics"].pop(_SETUP)
    current["fingerprint"]["unqualified"][_SETUP] = "corners_incomplete"
    ready = trial("ready", setup=0.4, knob=0.17)
    result = _compare(current, [ready])
    assert not result["experiments"]
    assert result["nextAction"] == "collect_measurements"
    assert result["points"][1]["pareto"]
    assert "measurement_missing" not in result["points"][1]["reasons"]


def test_absent_current_parameter_cannot_be_filled_from_a_recommendation(trial):
    current = trial("base")
    current["parametersComplete"] = False
    current["parameters"].pop(_KNOB)
    peer = trial("peer", setup=0.72, knob=0.33)
    result = _compare(current, [peer], before="peer")
    assert all(point["parameterChanges"] is None for point in result["points"])
    assert not result["experiments"]
    assert "parameter_evidence_incomplete" in result["reasons"]


def test_apparent_improvement_within_control_spread_requires_a_replay(trial):
    active = trial("current", setup=0.1)
    repeat = trial("unchanged", setup=0.3)
    candidate = trial("different", setup=0.2, knob=0.12)
    result = _compare(active, [candidate, repeat])
    (experiment,) = result["experiments"]
    assert experiment["type"] == "replay"
    assert experiment["repeats"] == 1 and experiment["conflicts"] == 1
    assert not next(p["pareto"] for p in result["points"] if p["workspaceId"] == "different")


def test_constraints_without_objectives_report_margins_but_do_not_choose_a_winner(trial):
    active, peer = trial("active", hold=-0.1), trial("peer", setup=0.52, knob=0.12)
    report = _compare(active, [peer], goals=[], limits=[_bound(0)], before="peer")
    assert report["nextAction"] == "select_objectives"
    assert report["deltas"] and not report["experiments"]
    assert [p["margins"] for p in report["points"]] == [[-0.1], [0.12]]
    assert not any(p["pareto"] for p in report["points"])


@pytest.mark.parametrize(
    "state",
    [
        {"execution": "gate_blocked", "gate": "blocked", "delivery": "blocked"},
        {"gate": "blocked", "eligibility": "excluded"},
        {"gate": "passed"},
    ],
)
def test_failed_hold_guard_does_not_hide_incomplete_control_evidence(trial, state):
    active = trial("active", hold=-0.03)
    active["states"].update(state, evidence="partial")
    peer = trial("recovered", hold=0.06, setup=0.28, knob=0.12)
    result = _compare(active, [peer], limits=[_bound(0)])
    assert {"constraint_failed", "evidence_incomplete"} <= set(result["points"][0]["reasons"])
    assert not result["experiments"]
    assert result["nextAction"] == "inspect_constraints"


@pytest.mark.parametrize("failure", ["failed", "resource_stopped", "cancelled"])
def test_failed_attempt_does_not_turn_an_isolated_measurement_into_a_frontier(trial, failure):
    good, bad = trial("ok"), trial("error", setup=0.8, knob=0.16)
    bad["states"].update(execution=failure, gate="unknown", evidence="partial", delivery="blocked")
    report = _compare(good, [bad])
    assert not report["experiments"]
    assert "no_comparable_peer" in report["points"][0]["reasons"]
    assert not any(p["pareto"] for p in report["points"])
    assert report["nextAction"] == "run_control"
    reverse = _compare(bad, [good])
    assert reverse["nextAction"] == "collect_measurements"
    assert not reverse["experiments"]


@pytest.mark.parametrize("failed_id", ["aa", "zz"])
def test_successful_source_wins_over_an_inherited_failed_duplicate(trial, failed_id):
    active = trial("active")
    witness = trial("witness", setup=0.4, knob=0.16)
    duplicate = copy.deepcopy(witness)
    duplicate["workspaceId"] = failed_id
    duplicate["states"].update(execution="failed", gate="unknown", evidence="partial")
    report = _compare(active, [duplicate, witness])
    points = {row["workspaceId"]: row for row in report["points"]}
    assert "repeated_measurement" in points[failed_id]["reasons"]
    assert points["witness"]["pareto"]
    (proposal,) = report["experiments"]
    assert proposal["workspaceId"] == "witness"
    assert proposal["repeats"] == 1 and proposal["conflicts"] == 0


def test_independent_failed_repeat_still_counts_as_counterevidence(trial):
    active = trial("active")
    witness = trial("witness", setup=0.4, knob=0.16)
    failed = trial("failed", knob=0.16)
    failed["states"].update(execution="failed", gate="unknown", evidence="partial")
    (proposal,) = _compare(active, [witness, failed])["experiments"]
    assert proposal["workspaceId"] == "witness"
    assert proposal["type"] == "replay"
    assert proposal["repeats"] == 2 and proposal["conflicts"] == 1
