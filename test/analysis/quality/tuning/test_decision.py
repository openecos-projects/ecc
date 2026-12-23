"""Contract for the one optional edit shared by CLI, Studio and Web."""

import json
from dataclasses import replace

import pytest

import test.analysis.quality.comparison.conftest as comparison_fixtures
from chipcompiler.analysis.quality.assessment import Assessment
from chipcompiler.analysis.quality.comparison import compare, fingerprint
from chipcompiler.analysis.quality.parameters import ParameterSnapshot
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.tuning import decision
from chipcompiler.cli.rendering.quality import _tuning_rows

archive = comparison_fixtures.archive

_KNOB = "timing_opt.hold_margin"
_GOAL = "sta_setup_wns"
_HOLD = "sta_hold_wns"


def _record(key, value):
    return {
        "key": key,
        "firstAffected": "timing_optimization",
        "outputOnly": False,
        "status": "resolved",
        "current": value,
        "resolved": value,
        "config": value,
        "default": value,
        "support": {"recommendable": True},
    }


@pytest.fixture
def example(archive, monkeypatch, tmp_path):
    prior, qol, notes = [], [], []
    monkeypatch.setattr(decision, "qor_hints", lambda *_: (qol, notes))
    monkeypatch.setattr(
        decision,
        "benchmark_hints",
        lambda *_: (prior, ["benchmark_matched"] if prior else [], "a" * 64 if prior else None),
    )
    (tmp_path / "project.json").write_text('{"schema_version":1,"workspaces":[]}')
    project = Project(tmp_path)

    def sample(name, *, knob=0.1, setup=0.12, hold=0.08):
        ws = archive(name)
        settings = ParameterSnapshot(
            {_KNOB: knob}, complete=True, reasons=[], checker=lambda *_: True
        )
        point = {
            "workspaceId": name,
            "workspaceRevision": ws.revision,
            "fingerprint": fingerprint(ws),
            "metrics": {_GOAL: setup, _HOLD: hold},
            "parameters": settings.values,
            "parametersComplete": True,
            "states": {
                "execution": "completed",
                "gate": "warning",
                "evidence": "complete",
                "delivery": "ready",
                "eligibility": "candidate",
            },
        }
        catalog = {"records": [_record(_KNOB, knob)], "complete": True}
        return Assessment(ws, {}, point, [], {}, {}, catalog, settings)

    def review(current, *peers, objectives=(_GOAL,), limit=None):
        bounds = (
            [{"metric": _HOLD, "operator": ">=", "value": limit, "unit": "ns"}]
            if limit is not None
            else []
        )
        comparison = compare(
            current.sample,
            [x.sample for x in peers],
            objectives=list(objectives),
            constraints=bounds,
            baseline_id=peers[0].ws.workspace_id if peers else None,
        )
        return decision.adjudicate(project, current, list(peers), comparison)

    return sample, review, prior, qol, notes


def _prior(value, *, key=_KNOB):
    return {"key": key, "value": value, "origin": "calibration-1", "samples": 3}


def test_priority_and_disagreement_never_make_a_second_patch(example):
    sample, review, prior, qor, _ = example
    base, peer = sample("base"), sample("fast", knob=0.05, setup=0.16, hold=0.04)
    prior.extend([_prior(0.04), _prior(0.05)])
    qor.append({"key": _KNOB, "value": 0.09, "origin": "sta.setup"})
    comparison, result = review(base, peer)
    assert result["action"] == "verify_project"
    assert result["selection"] == {
        "source": "project",
        "workspaceId": "fast",
        "key": _KNOB,
        "from": 0.1,
        "to": 0.05,
    }
    assert [(row["source"], row["disposition"]) for row in result["references"]] == [
        ("project", "supports"),
        ("benchmark", "conflict"),
        ("benchmark", "supports"),
        ("qor", "conflict"),
        ("default", "deferred"),
    ]
    (trial,) = comparison["experiments"]
    assert trial["workspaceId"] == result["selection"]["workspaceId"]
    assert trial["regressed"] == [_HOLD]
    assert comparison["nextAction"] == "verify_one_change"
    assert review(base, peer) == (comparison, result)
    text = _tuning_rows({"tuning": result, "parameters": base.parameters})
    assert text[0].startswith("Next  verify_project")
    assert "first affected=timing_optimization" in text[1]
    assert "sta.setup" in " ".join(text)
    prior.clear()
    new, changed = review(base, peer)
    assert new == comparison
    assert changed["decisionDigest"] != result["decisionDigest"]


def test_measurements_survive_stricter_constraints_but_value_does_not(example):
    sample, review, *_ = example
    safe, fast = sample("safe"), sample("fast", knob=0.05, setup=0.16, hold=0.04)
    a, first = review(safe, fast, limit=0)
    b, second = review(safe, fast, limit=0.06)
    assert first["selection"] and first["reasons"][0] == "project_verified"
    assert a["dataDigest"] == b["dataDigest"] and a["policyDigest"] != b["policyDigest"]
    assert first["decisionDigest"] != second["decisionDigest"]
    assert second["action"] == "review_constraints" and second["selection"] is None
    assert b["experiments"] == [] and b["nextAction"] == "inspect_constraints"
    assert second["references"][0]["reason"] == "constraint_failed"
    # Reversing the review is legitimate. It recovers the violated hold bound.
    c, reverse = review(fast, safe, limit=0.06)
    assert reverse["selection"]["to"] == 0.1
    assert c["experiments"][0]["regressed"] == [_GOAL]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"delivery": "blocked"}, "resolve_blockers"),
        ({"gate": "blocked"}, "resolve_blockers"),
        ({"execution": "failed"}, "review_evidence"),
        ({"execution": "running"}, "review_evidence"),
        ({"evidence": "partial"}, "review_evidence"),
        ({"evidence": "conflict"}, "review_evidence"),
    ],
)
def test_incomplete_or_blocked_workspaces_get_no_proposal(example, change, expected):
    sample, review, prior, *_ = example
    prior.append(_prior(0.07))
    active, better = sample("base"), sample("better", knob=0.05, setup=0.2)
    active.sample["states"].update(change)
    comparison, report = review(active, better)
    assert report["action"] == expected
    assert report["selection"] is None and not comparison["experiments"]


def test_corrupt_or_missing_inputs_cannot_enable_a_trial(example):
    sample, review, prior, _, notes = example
    prior.append(_prior(0.05))
    base, peer = sample("base"), sample("better", knob=0.05, setup=0.2)
    for reason in ("gate_blocked", "evidence_conflict"):
        notes[:] = [reason]
        comparison, result = review(base, peer)
        assert result["selection"] is None and not comparison["experiments"]
        assert result["reasons"][0] == reason
    notes[:] = ["qor_stale"]
    assert review(base, peer)[1]["action"] == "verify_project"
    prior.clear()
    assert review(base, peer, objectives=())[1]["action"] == "select_objectives"
    del base.sample["metrics"][_GOAL]
    assert review(base, peer)[1]["reasons"][0] == "measurement_missing"
    base.settings = replace(base.settings, complete=False)
    assert review(base, peer)[1]["reasons"][0] == "parameters_incomplete"
    base.parameters["records"][0]["status"] = "drift"
    assert review(base, peer)[1]["reasons"][0] == "parameter_drift"


def test_unverified_run_is_a_replay_and_competing_goals_are_review_only(example):
    sample, review, *_ = example
    safe, mixed = sample("base"), sample("mixed", knob=0.05, setup=0.16, hold=0.04)
    mixed.sample["fingerprint"]["incomplete"] = ["tools"]
    comparison, result = review(safe, mixed)
    assert result["action"] == "replay_project" and comparison["experiments"][0]["type"] == "replay"
    comparison, result = review(safe, mixed, objectives=(_GOAL, _HOLD))
    assert result["action"] == "review_tradeoffs"
    assert not comparison["experiments"] and not result["selection"]


def test_repeats_and_counterexamples_override_external_evidence(example):
    sample, review, prior, *_ = example
    prior.append(_prior(0.05))
    base, peer = sample("base"), sample("better", knob=0.05, setup=0.21)
    worse = sample("worse", knob=0.05, setup=0.07)
    for others in ([worse], [peer, worse]):
        comparison, result = review(base, *others)
        assert not result["selection"] and not comparison["experiments"]
        assert result["reasons"][0] == "project_counterevidence"
        ref = next(row for row in result["references"] if row["source"] == "benchmark")
        assert ref["disposition"] == "deferred" and ref["reason"] == "project_counterevidence"


def test_prior_requires_positive_sample_count_and_source_identity(example):
    sample, review, prior, qor, _ = example
    base = sample("base")
    assert review(base)[1]["action"] == "run_control"
    qor.append({"key": _KNOB, "origin": "timing", "value": 0.06})
    assert review(base)[1]["action"] == "inspect_reference"
    prior.extend(
        [
            {**_prior(0.1), "samples": 0},
            {**_prior(0.11), "origin": "../secret"},
            _prior("run --shell"),
            _prior(0.12, key="external"),
        ]
    )
    result = review(base)[1]
    assert not result["selection"] and "secret" not in json.dumps(result)
    prior.append(_prior(0.05))
    comparison, result = review(base)
    assert result["action"] == "inspect_benchmark"
    assert result["selection"]["workspaceId"] is None and result["selection"]["to"] == 0.05
    assert not comparison["experiments"]
    prior.append(_prior(0.08))
    result = review(base)[1]
    assert result["action"] == "review_tradeoffs" and not result["selection"]
    assert result["reasons"][0] == "competing_values"


@pytest.mark.parametrize(
    "fault", ["outputOnly", "unregistered", "unsupported", "unresolved", "config", "preview"]
)
def test_ineligible_or_ineffective_edits_never_become_values(example, fault):
    sample, review, prior, *_ = example
    prior.append(_prior(0.05))
    base, fast = sample("base"), sample("better", knob=0.05, setup=0.21)
    record = base.parameters["records"][0]
    if fault == "outputOnly":
        record["outputOnly"] = True
    elif fault == "unsupported":
        record["support"]["recommendable"] = False
    elif fault == "unregistered":
        base.parameters["records"].clear()
    elif fault == "unresolved":
        record.pop("resolved")
    elif fault == "config":
        record["config"] = 0.07
    else:
        base.settings = replace(base.settings, checker=lambda *_: False)
    comparison, result = review(base, fast)
    assert result["selection"] is None and not comparison["experiments"]
    assert comparison["nextAction"] != "verify_one_change"
    if fault in ("outputOnly", "unsupported", "unregistered"):
        assert not result["references"]


def test_reference_limit_keeps_selected_value_and_exposes_omitted_count(example):
    sample, review, prior, qor, _ = example
    base = sample("base")
    prior.append(_prior(0.05))
    qor.extend({"key": _KNOB, "origin": f"hypothesis{i}", "value": 0.06} for i in range(90))
    result = review(base)[1]
    assert result["references"][0]["disposition"] == "reference"
    assert result["references"][0]["value"] == result["selection"]["to"]
    assert len(result["references"]) == 48 and result["omitted"] == 44


def test_rejected_or_contradicted_best_value_does_not_mask_an_eligible_peer(example):
    sample, review, *_ = example
    base = sample("base")
    usable = sample("usable", knob=0.06, setup=0.17)
    dubious = sample("dubious", knob=0.03, setup=0.22)
    assert review(base, usable, dubious)[1]["selection"]["workspaceId"] == "dubious"
    base.settings = replace(base.settings, checker=lambda key, target: target != 0.03)
    comparison, choice = review(base, usable, dubious)
    assert choice["selection"]["workspaceId"] == "usable"
    assert not next(p for p in comparison["points"] if p["workspaceId"] == "usable")["pareto"]
    assert any(r["reason"] == "preview_unavailable" for r in choice["references"])
    base.settings = replace(base.settings, checker=lambda *_: True)
    recheck = sample("failed", knob=0.03, setup=0.08)
    comparison, choice = review(base, usable, dubious, recheck)
    assert choice["selection"]["workspaceId"] == "usable"
    assert any(r["reason"] == "project_counterevidence" for r in choice["references"])
    assert [t["workspaceId"] for t in comparison["experiments"]] == ["usable"]


def test_nonphysical_change_cannot_beat_a_reproducible_physical_trial(example):
    sample, review, *_ = example
    base, peer, export = (
        sample("base"),
        sample("peer", knob=0.04, setup=0.16),
        sample("export", setup=0.31),
    )
    output = "route.RT.-output_inter_result"
    record = _record(output, "0")
    record["support"]["recommendable"] = False
    base.parameters["records"].append(record)
    for item, value in ((base, "0"), (peer, "0"), (export, "1")):
        item.sample["parameters"][output] = value
    comparison, choice = review(base, peer, export)
    assert [t["workspaceId"] for t in comparison["experiments"]] == ["peer"]
    assert choice["selection"]["key"] == _KNOB
    assert all(row["key"] != output for row in choice["references"])


@pytest.mark.parametrize(
    ("previous", "new", "accepted"),
    [(0.10, 0.20, False), (0.50, 0.15, False), (0.45, 0.40, False), (0.42, 0.45, True)],
)
def test_project_evidence_never_lowers_utilization_without_routed_evidence(
    example, previous, new, accepted
):
    sample, review, *_ = example
    base, peer = sample("base"), sample("peer", setup=0.18)
    key = "floorplan.core_util"
    for item, value in ((base, previous), (peer, new)):
        item.sample["parameters"][key] = value
        item.parameters["records"].append(_record(key, value))
    comparison, choice = review(base, peer)
    assert bool(comparison["experiments"]) is accepted
    assert bool(choice["selection"]) is accepted
    if not accepted:
        assert choice["reasons"][0] == "invalid_candidate"
