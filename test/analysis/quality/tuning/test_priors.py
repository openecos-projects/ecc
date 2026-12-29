"""The benchmark adapter requires an independent, measured, single-edit pair."""

import copy
import hashlib
import json

import pytest

import test.analysis.quality.comparison.conftest as comparison_fixtures
from chipcompiler.analysis.quality.assessment import Assessment
from chipcompiler.analysis.quality.comparison import fingerprint
from chipcompiler.analysis.quality.comparison.provenance import digest
from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.parameters import ParameterSnapshot
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.tuning.priors import benchmark_hints, observations
from chipcompiler.data.step.projection import results_digest
from test.analysis.quality.conftest import write_json

archive = comparison_fixtures.archive
_KEY = "sta.max_paths"
_METRIC = "sta_setup_wns"
_QUERY = {"objectives": [_METRIC], "constraints": []}
_RELEASE = {
    "build_commit": "a" * 40,
    "ecc_version": "1",
    "pdk_id": "process",
    "pdk_version": "process-r2",
    "pdk_marker_sha256": "d" * 40,
    "tools": {"route-engine": "b" * 64},
}


def _seal(document: dict) -> None:
    ext = document["extensions"]["project_tuning"]
    ext.pop("evidence_digest", None)
    ext["evidence_digest"] = digest(ext)


def _export(rows: list[dict]) -> dict:
    doc = {
        "schema_version": 1,
        "release_id": "campaign-A",
        "fingerprint": copy.deepcopy(_RELEASE),
        "extensions": {
            "project_tuning": {
                "schema_version": 1,
                "analysis_version": "benchmark-quality-v2",
                "release_id": "campaign-A",
                "data_digest": digest(rows),
                "policy_digest": digest(_QUERY),
                "excluded": {},
                "observations": rows,
            }
        },
    }
    _seal(doc)
    return doc


def _receipt(item: Assessment) -> dict:
    return {
        "workspace_id": item.ws.workspace_id,
        "flow": {
            "run_id": item.ws.flow["run_id"],
            "step_results_digest": item.ws.flow["step_results_digest"],
            "returncode": 0,
        },
        "release": copy.deepcopy(_RELEASE),
    }


@pytest.fixture
def evidence(tmp_path, archive):
    names = ("base", "trial", "repeat")
    for name in names:
        archive(name)
    write_json(
        tmp_path / "project.json",
        {"schema_version": 1, "workspaces": [{"workspace_id": name} for name in names]},
    )
    project = Project(tmp_path)

    def point(name, paths, setup, *, receipt=False):
        ws = project.workspace(name)
        marker = results_digest(ws.steps)
        ws.flow["step_results_digest"] = marker
        ws.snapshot["flow"]["step_results_digest"] = marker
        if receipt:
            ws.flow.pop("tools")
            ws.flow.pop("build_commit")
            ws.snapshot["workspaceSpec"]["pdk"].pop("commit")
        settings = ParameterSnapshot(
            {_KEY: paths, "db.thread_number": 2}, complete=True, reasons=[]
        )
        sample = {
            "workspaceId": name,
            "workspaceRevision": ws.revision,
            "parametersComplete": True,
            "parameters": settings.values,
            "metrics": {_METRIC: setup},
            "states": {
                "execution": "completed",
                "gate": "passed",
                "evidence": "complete",
                "delivery": "not_requested",
                "eligibility": "review",
            },
            "fingerprint": fingerprint(
                ws, revisions={"sta": "v1"}, metric_sources={_METRIC: "sta/all_configured_corners"}
            ),
        }
        return Assessment(ws, {}, sample, [], {}, {}, {}, settings)

    return project, point


@pytest.fixture
def pair(evidence):
    project, point = evidence
    base, trial = point("base", 1200, 0.1), point("trial", 900, 0.2)
    document = _export(observations(base, trial, _KEY))
    path = project.path / "analysis/agent_priors.json"
    return project, base, trial, document, path


def test_only_local_explicit_artifact_is_read(pair, monkeypatch):
    project, base, _, doc, path = pair
    foreign = project.path / "other.json"
    write_json(foreign, doc)
    monkeypatch.setenv("ECC_AGENT_PRIORS_PATH", str(foreign))
    base.ws.snapshot["parameters"]["qor_agent_priors_path"] = str(foreign)
    assert benchmark_hints(project, base, _QUERY) == ([], [], None)
    assert not path.parent.exists()
    write_json(path, doc)
    assert not project.unchanged()


def test_one_pair_supports_one_hint_and_raw_digest_without_writes(pair):
    project, base, trial, doc, path = pair
    rows = doc["extensions"]["project_tuning"]["observations"]
    assert len(rows) == 1 and rows[0]["verified"]
    rows.append(copy.deepcopy(rows[0]))
    _seal(doc)
    blob = json.dumps(doc, indent=2).encode()
    path.parent.mkdir()
    path.write_bytes(blob)
    before = {f: f.stat().st_mtime_ns for f in project.path.rglob("*")}
    expected = [{"key": _KEY, "value": 900, "origin": "campaign-A", "samples": 1}]
    assert benchmark_hints(project, base, _QUERY) == (
        expected,
        ["benchmark_matched"],
        hashlib.sha256(blob).hexdigest(),
    )
    assert project.unchanged() and base.ws.unchanged() and trial.ws.unchanged()
    assert before == {f: f.stat().st_mtime_ns for f in project.path.rglob("*")}
    path.write_bytes(blob + b"\n")
    assert not project.unchanged()


@pytest.mark.parametrize("kind", ["file", "directory", "oversize", "workspace"])
def test_prior_cannot_follow_links_or_enter_a_workspace(pair, kind):
    project, base, _, doc, path = pair
    prior = project.path / "other/agent_priors.json"
    write_json(prior, doc)
    if kind == "directory":
        path.parent.symlink_to(prior.parent)
    elif kind == "file":
        path.parent.mkdir()
        path.symlink_to(prior)
    elif kind == "workspace":
        project.document["workspaces"].append({"workspace_id": "analysis"})
        write_json(path, doc)
    else:
        path.parent.mkdir()
        with path.open("wb") as stream:
            stream.truncate(4 * MIB + 1)
    hints, _, sha = benchmark_hints(project, base, _QUERY)
    assert hints == [] and sha is None


@pytest.mark.parametrize("raw", [b"", b"[]", b"{", b'{"x":NaN}', b'{"x":1,"x":2}', b"\xff"])
def test_malformed_or_ambiguous_json_is_inert(pair, raw):
    project, base, _, _, path = pair
    path.parent.mkdir()
    path.write_bytes(raw)
    assert benchmark_hints(project, base, _QUERY) == (
        [],
        ["benchmark_unverified"],
        hashlib.sha256(raw).hexdigest(),
    )


def test_legacy_aggregate_never_turns_into_a_per_project_edit(pair):
    project, base, _, doc, path = pair
    doc["extensions"] = {}
    doc["knob_sensitivities"] = {
        _KEY: {"recommended_by_goal": {"max_frequency": 900}, "sample_count": 250}
    }
    checksum = write_json(path, doc)
    assert benchmark_hints(project, base, _QUERY) == ([], ["benchmark_unverified"], checksum)


@pytest.mark.parametrize(
    "field,value",
    [
        ("build_commit", "f" * 40),
        ("ecc_version", "2.0"),
        ("pdk_version", "process-r3"),
        ("pdk_id", "other"),
        ("tools", {"route-engine": "e" * 64}),
        ("pdk_marker_sha256", "0" * 64),
    ],
)
def test_reported_environment_is_exact_not_just_a_major_version(pair, field, value):
    project, base, _, doc, path = pair
    doc["fingerprint"][field] = value
    checksum = write_json(path, doc)
    assert benchmark_hints(project, base, _QUERY) == ([], ["benchmark_incompatible"], checksum)


@pytest.mark.parametrize(
    "field,value",
    [
        ("verified", False),
        ("verified", 1),
        ("control_run", None),
        ("variant_run", "x"),
        ("control_proof", None),
        ("variant_proof", None),
        ("release_digest", None),
        ("sample_count", 0),
        ("sample_count", True),
        ("sample_count", 2),
        ("observed", True),
        ("observed", None),
        ("baseline", None),
        ("metric_context", "bad"),
        ("baseline_parameters_digest", None),
        ("variant_parameters_digest", None),
        ("baseline_value", True),
        ("key", "sta.unknown"),
        ("unit", "s"),
        ("axes", {}),
        ("value", "file:///sensitive"),
        ("value", "sha256:" + "c" * 64),
    ],
)
def test_tampered_pair_remains_ineligible_even_when_rehashed(pair, field, value):
    project, base, _, doc, path = pair
    doc["extensions"]["project_tuning"]["observations"][0][field] = value
    _seal(doc)
    write_json(path, doc)
    assert not benchmark_hints(project, base, _QUERY)[0]


@pytest.mark.parametrize(
    "kind", ["release", "checksum", "schema", "extension", "hidden", "too_many"]
)
def test_untrusted_or_unidentified_releases_are_ignored(pair, kind):
    project, base, _, doc, path = pair
    ext = doc["extensions"]["project_tuning"]
    if kind == "release":
        doc["release_id"] = "different"
    elif kind == "checksum":
        ext["observations"][0]["observed"] = 99
    elif kind == "schema":
        doc["schema_version"] = True
    elif kind == "extension":
        ext["schema_version"] = 2
        _seal(doc)
    elif kind == "hidden":
        doc["release_id"] = ext["release_id"] = "/secret/campaign"
        _seal(doc)
    else:
        ext["observations"] = [{}] * 4097
        _seal(doc)
    checksum = write_json(path, doc)
    assert benchmark_hints(project, base, _QUERY) == ([], ["benchmark_unverified"], checksum)


@pytest.mark.parametrize(
    "objectives,constraints,reason",
    [
        ([], [], "objective_missing"),
        (["sta_frequency_mhz"], [], "benchmark_incompatible"),
        ([_METRIC, "die_area"], [], "benchmark_constraints_unknown"),
        (
            [_METRIC],
            [{"metric": "sta_hold_wns", "operator": ">=", "value": 0, "unit": "ns"}],
            "benchmark_constraints_unknown",
        ),
    ],
)
def test_no_goal_substitution_or_unproven_guards(pair, objectives, constraints, reason):
    project, base, _, doc, path = pair
    checksum = write_json(path, doc)
    policy = {"objectives": objectives, "constraints": constraints}
    assert benchmark_hints(project, base, policy) == ([], [reason], checksum)


@pytest.mark.parametrize(
    "case", ["second_knob", "same_attempt", "different_inputs", "different_metric", "not_resolved"]
)
def test_export_requires_a_controlled_pair(pair, case):
    _, base, trial, _, _ = pair
    if case == "second_knob":
        trial.settings.values["db.thread_number"] = 8
    elif case == "same_attempt":
        trial.sample["fingerprint"]["metricProofs"] = base.sample["fingerprint"]["metricProofs"]
    elif case == "different_inputs":
        trial.sample["fingerprint"]["axes"]["inputs"] = "3" * 64
    elif case == "different_metric":
        trial.sample["fingerprint"]["metricContexts"][_METRIC] = "f" * 64
    else:
        base.settings.values[_KEY] = "sha256:" + "a" * 64
    assert not observations(base, trial, _KEY)


def test_repeat_counts_and_contradictions_use_distinct_metric_attempts(evidence):
    project, point = evidence
    base = point("base", 1200, 0.1)
    path = project.path / "analysis/agent_priors.json"
    first = observations(base, point("trial", 900, 0.2), _KEY)
    second = observations(base, point("repeat", 900, 0.3), _KEY)
    write_json(path, _export(first + second))
    assert benchmark_hints(project, base, _QUERY)[0] == [
        {"key": _KEY, "value": 900, "origin": "campaign-A", "samples": 2}
    ]
    second = observations(base, point("repeat", 900, -0.1), _KEY)
    checksum = write_json(path, _export(first + second))
    assert benchmark_hints(project, base, _QUERY) == ([], ["benchmark_conflict"], checksum)


@pytest.mark.parametrize("field", ["variant_proof", "observed", "value"])
def test_one_run_cannot_claim_multiple_improving_results(pair, field):
    project, base, _, doc, path = pair
    rows = doc["extensions"]["project_tuning"]["observations"]
    duplicate = dict(rows[0])
    if field == "value":
        duplicate["value"] = 850
        duplicate["variant_parameters_digest"] = digest({**base.settings.values, _KEY: 850})
    elif field == "observed":
        duplicate["observed"] = 0.3
    else:
        duplicate[field] = "5" * 64
    checksum = write_json(path, _export([*rows, duplicate]))
    assert benchmark_hints(project, base, _QUERY) == ([], ["benchmark_conflict"], checksum)


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "workspace",
        "run",
        "results",
        "returncode",
        "tools",
        "other_project",
        "metric",
        "failed",
        "ledger",
    ],
)
def test_receipt_can_supply_missing_identity_only_for_its_recorded_control(evidence, case):
    project, point = evidence
    base = point("base", 1200, 0.1, receipt=True)
    trial = point("trial", 900, 0.2, receipt=True)
    left, right = _receipt(base), _receipt(trial)
    if case == "workspace":
        left["workspace_id"] = "other"
    elif case == "run":
        right["flow"]["run_id"] = "foreign"
    elif case == "results":
        right["flow"]["step_results_digest"] = "sha256:" + "e" * 64
    elif case == "returncode":
        left["flow"]["returncode"] = False
    elif case == "tools":
        right["release"]["tools"] = {}
    elif case == "failed":
        trial.sample["states"]["execution"] = "failed"
    rows = observations(base, trial, _KEY, control_run=left, variant_run=right)
    path = project.path / "analysis/agent_priors.json"
    checksum = write_json(path, _export(rows))
    if case == "other_project":
        base = point("repeat", 1200, 0.1, receipt=True)
    elif case == "metric":
        base.sample["metrics"][_METRIC] = 0.08
    elif case == "ledger":
        base.ws.steps[0]["runtime"] = "0:0:01"
    result = benchmark_hints(project, base, _QUERY)
    if case == "match":
        assert result == (
            [{"key": _KEY, "value": 900, "origin": "campaign-A", "samples": 1}],
            ["benchmark_matched"],
            checksum,
        )
    else:
        assert result == ([], ["benchmark_unverified"], checksum)


@pytest.mark.parametrize("kind", ["old_export", "missing", "bool_count", "inheritance", "mismatch"])
def test_execution_budget_is_required_at_export_and_consumption(pair, kind):
    project, base, trial, doc, path = pair
    row = doc["extensions"]["project_tuning"]["observations"][0]
    assert row["execution_budget"] == base.ws.started["execution_budget"]
    if kind == "old_export":
        del row["execution_budget"]
    elif kind == "missing":
        for sample in (base, trial):
            sample.ws.started.pop("execution_budget")
        assert observations(base, trial, _KEY)[0]["verified"] is False
    elif kind == "bool_count":
        base.ws.started["execution_budget"]["threads"] = True
    elif kind == "inheritance":
        base.ws.started["steps"] = ["sta"]
    else:
        row["execution_budget"]["max_parallel_steps"] += 1
    _seal(doc)
    checksum = write_json(path, doc)
    reason = "benchmark_incompatible" if kind == "mismatch" else "benchmark_budget_unverified"
    assert benchmark_hints(project, base, _QUERY) == ([], [reason], checksum)


def test_tool_thread_count_is_not_a_ppa_tuning_hint(pair):
    _, base, trial, _, _ = pair
    trial.settings.values[_KEY] = base.settings.values[_KEY]
    trial.settings.values["db.thread_number"] += 1
    assert not observations(base, trial, "db.thread_number")


@pytest.mark.parametrize("case", ["same", "legacy", "wrong", "bad_build", "malformed", "alias"])
def test_binary_tool_digests_never_match_source_commit_identities(pair, case):
    project, base, trial, doc, path = pair
    for item in (base, trial):
        item.ws.started.update(tool_identity_schema=1, tools={"route_engine": "b" * 64})
        item.sample["fingerprint"] = fingerprint(
            item.ws, revisions={"sta": "v1"}, metric_sources={_METRIC: "sta/all_configured_corners"}
        )
    left, right = _receipt(base), _receipt(trial)
    for run in (left, right):
        run["release"]["tool_identity_schema"] = 1
    if case == "bad_build":
        left["release"]["tools"] = {"route-engine": "b" * 40}
    elif case == "malformed":
        left["release"]["tool_identity_schema"] = True
    rows = observations(base, trial, _KEY, control_run=left, variant_run=right)
    doc = _export(rows)
    if case != "legacy":
        doc["fingerprint"]["tool_identity_schema"] = 1
    if case == "wrong":
        doc["fingerprint"]["tools"]["route-engine"] = "c" * 64
    if case == "alias":
        base.ws.started["tools"]["route-engine"] = "c" * 64
    write_json(path, doc)
    hints, reasons, _ = benchmark_hints(project, base, _QUERY)
    if case == "same":
        assert hints and reasons == ["benchmark_matched"]
    else:
        assert not hints


@pytest.mark.parametrize("field", ["pdk_sha256", "pdk_marker_sha256", "libraries"])
def test_incomplete_typed_process_cannot_fall_back_to_a_legacy_marker(pair, field):
    project, base, trial, _, path = pair
    receipt = {
        "schema_version": 1,
        "pdk_sha256": "6" * 64,
        "pdk_marker_sha256": "7" * 64,
        "libraries": [
            {
                "corner": corner,
                "temperature": temperature,
                "paths_sha256": digest([f"{corner}.lib"]),
                "sha256": [value * 64],
            }
            for corner, temperature, value in (("cold", -10, "3"), ("hot", 100, "4"))
        ],
    }
    for item in (base, trial):
        item.ws.started["process_identity"] = copy.deepcopy(receipt)
        item.sample["fingerprint"] = fingerprint(
            item.ws, revisions={"sta": "v1"}, metric_sources={_METRIC: "sta/all_configured_corners"}
        )
    rows = observations(base, trial, _KEY)
    assert rows and rows[0]["verified"]
    doc = _export(rows)
    doc["fingerprint"].update(
        pdk_sha256=receipt["pdk_sha256"], pdk_marker_sha256=receipt["pdk_marker_sha256"]
    )
    write_json(path, doc)
    assert benchmark_hints(project, base, _QUERY)[0]
    if field == "libraries":
        for item in (base, trial):
            item.ws.started["process_identity"]["libraries"][0]["sha256"] = ["0" * 64]
            item.sample["fingerprint"] = fingerprint(
                item.ws,
                revisions={"sta": "v1"},
                metric_sources={_METRIC: "sta/all_configured_corners"},
            )
        assert not any(row["verified"] for row in observations(base, trial, _KEY))
    else:
        doc["fingerprint"][field] = "9" * 64
        write_json(path, doc)
    assert not benchmark_hints(project, base, _QUERY)[0]
