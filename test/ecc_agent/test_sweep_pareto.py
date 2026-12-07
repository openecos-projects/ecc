import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from ecc_agent.main import _discover, _parser
from ecc_agent.mcp.registry import ToolError
from ecc_agent.tools.runner import EccSubprocessRunner
from ecc_agent.tools.sweep import compute_pareto_comparison

_PLAN = {
    "workspaceId": "base",
    "prefix": "cand_sweep",
    "from": "cts",
    "to": "sta",
    "variants": [
        {"sets": ["cts.max_fanout=12"]},
        {"suffix": "compact", "label": "Compact", "sets": ["cts.max_fanout=8"]},
        {"sets": ["cts.max_fanout=16"]},
    ],
}
_TARGETS = ["cand_sweep_v1", "cand_sweep_compact", "cand_sweep_v3"]


def _entry(workspace, status="succeeded", **metrics):
    return {"workspaceId": workspace, "status": status, "metrics": metrics}


def test_pareto_dominance_tradeoffs_and_missing_metrics():
    baseline = _entry("base", wnsNs=-0.5, coreAreaUm2=125, drcCount=3)
    candidates = [
        _entry("dirty", wnsNs=0.1, tnsNs=0, coreAreaUm2=100, drcCount=5),
        _entry("clean", "warning", wnsNs=0.1, tnsNs=0, coreAreaUm2=110, drcCount=0),
        _entry("slower", wnsNs=-0.2, coreAreaUm2=120, drcCount=1),
        _entry("failed", "failed", wnsNs=1, tnsNs=0, coreAreaUm2=80, drcCount=0),
        _entry("unknown", "incomplete", wnsNs=True, wirelengthUm=float("inf")),
    ]
    report = compute_pareto_comparison("base", baseline, candidates)
    assert compute_pareto_comparison("base", baseline, reversed(candidates)) == report
    assert report["objectives"] == ["wns", "tns", "area", "drc"]
    assert report["paretoFrontier"] == ["clean", "dirty", "failed", "unknown"]
    assert report["recommendedCandidateId"] == "clean"
    assert report["adoptRequiresConfirmation"] is True
    assert [
        (row["workspaceId"], row["rank"], row["dominatedBy"]) for row in report["candidates"]
    ] == [
        ("clean", 1, []),
        ("dirty", 2, []),
        ("failed", 3, []),
        ("unknown", 4, []),
        ("slower", 5, ["clean"]),
    ]
    assert report["candidates"][0]["deltas"] == {
        "wnsNs": 0.6,
        "tnsNs": None,
        "coreAreaUm2": -15,
        "drcCount": -3,
    }
    assert report["candidates"][3]["metrics"] == dict.fromkeys(
        ("wnsNs", "tnsNs", "coreAreaUm2", "utilization", "drcCount", "lvsClean", "wirelengthUm")
    )


def test_pareto_objective_subset_and_recommendation_order():
    candidates = [
        _entry("lvs-fail", wnsNs=9, drcCount=0, lvsClean=False, wirelengthUm=100),
        _entry("wns", wnsNs=1, tnsNs=0, coreAreaUm2=10, drcCount=0, wirelengthUm=100),
        _entry("tns", wnsNs=2, tnsNs=-1, coreAreaUm2=10, drcCount=0, wirelengthUm=100),
        _entry("area", wnsNs=2, tnsNs=0, coreAreaUm2=30, drcCount=0, wirelengthUm=100),
        _entry("z-tie", wnsNs=2, tnsNs=0, coreAreaUm2=20, drcCount=0, wirelengthUm=100),
        _entry("a-tie", wnsNs=2, tnsNs=0, coreAreaUm2=20, drcCount=0, wirelengthUm=100),
        _entry("longer", wnsNs=10, drcCount=0, wirelengthUm=120),
    ]
    report = compute_pareto_comparison("base", {}, candidates, ["wirelength"])
    assert report["recommendedCandidateId"] == "a-tie"
    assert [row["workspaceId"] for row in report["candidates"]] == [
        "a-tie",
        "z-tie",
        "area",
        "tns",
        "wns",
        "lvs-fail",
        "longer",
    ]
    assert report["candidates"][-1]["dominatedBy"] == [
        "a-tie",
        "area",
        "lvs-fail",
        "tns",
        "wns",
        "z-tie",
    ]
    failed = compute_pareto_comparison("base", {}, [_entry("failed", "failed")])
    assert failed["recommendedCandidateId"] is None


@pytest.fixture
def local_sweep(tmp_path, monkeypatch):
    manifest = tmp_path / "project.json"
    base = tmp_path / "base"
    base.mkdir()
    manifest.write_text(
        json.dumps({"workspaces": [{"workspace_id": "base", "workspace_path": "base"}]})
    )
    run = Mock()
    monkeypatch.setattr(EccSubprocessRunner, "run", run)

    def call(name, args, policy="candidate"):
        _, registry = _discover(
            _parser().parse_args(["--project", str(tmp_path), "--policy", policy])
        )
        assert registry is not None
        result = registry.call(name, args)
        content = result["content"]
        assert isinstance(content, list)
        return result["isError"], json.loads(content[0]["text"])

    return manifest, run, call


def _mock_creation(manifest, *, fail_at=None):
    revisions = {}

    def execute(*args, **_kwargs):
        workspaces = json.loads(manifest.read_text())["workspaces"]
        if args[:2] == ("workspace", "fork"):
            source, target = args[-2:]
            if (target, "fork") == fail_at:
                raise ToolError("injected fork failure")
            (manifest.parent / target).mkdir()
            workspaces.append(
                {"workspace_id": target, "workspace_path": target, "source_workspace_id": source}
            )
            revisions[target] = 1
            manifest.write_text(json.dumps({"workspaces": workspaces}))
            return [{"workspace_revision": 1}]
        if args[:2] == ("workspace", "delete"):
            target = args[-1]
            assert f"--expected-revision={revisions[target]}" in args
            (manifest.parent / target).rmdir()
            workspaces = [row for row in workspaces if row["workspace_id"] != target]
            manifest.write_text(json.dumps({"workspaces": workspaces}))
            return ""
        target = args[args.index("--workspace") + 1]
        if args[:2] == ("param", "apply"):
            assert f"--expected-revision={revisions[target]}" in args
            if (target, "patch") == fail_at:
                raise ToolError("injected patch failure")
            revisions[target] += 1
            return [{"workspace_revision": revisions[target]}]
        assert args[0] == "run"
        if (target, "run") == fail_at:
            raise ToolError("injected run failure")
        return "finished"

    return execute


@pytest.mark.parametrize("run_immediately", [False, True])
def test_local_sweep_creates_three_candidates(local_sweep, run_immediately):
    manifest, runner, call = local_sweep
    runner.side_effect = _mock_creation(manifest, fail_at=(_TARGETS[1], "run"))
    plan = (
        {**_PLAN, "runImmediately": True, "skipDisplayPlots": False} if run_immediately else _PLAN
    )
    error, result = call("ecc_sweep_create", plan)
    assert not error
    outcomes = [candidate.pop("run", None) for candidate in result["created"]]
    if run_immediately:
        assert outcomes == [
            {"status": "succeeded", "workspaceId": _TARGETS[0], "output": "finished"},
            {"status": "failed", "error": "injected run failure"},
            {"status": "succeeded", "workspaceId": _TARGETS[2], "output": "finished"},
        ]
    else:
        assert outcomes == [None] * 3
    assert result == {
        "sourceWorkspaceId": "base",
        "from": "cts",
        "to": "sta",
        "created": [
            {
                "candidateId": target,
                "workspace": [{"workspace_revision": 1}],
                "parameters": [{"workspace_revision": 2}],
                **({"label": variant["label"]} if "label" in variant else {}),
            }
            for target, variant in zip(_TARGETS, _PLAN["variants"], strict=True)
        ],
    }
    assert [
        row["source_workspace_id"] for row in json.loads(manifest.read_text())["workspaces"][1:]
    ] == ["base"] * 3
    calls = [invocation.args for invocation in runner.call_args_list]
    set_plots = f"--set=flow.skip_display_plots={'false' if run_immediately else 'true'}"
    assert all(set_plots in args for args in calls if args[:2] == ("param", "apply"))
    runs = [args for args in calls if args[0] == "run"]
    assert [args[4] for args in runs] == (_TARGETS if run_immediately else [])
    assert all(args[-3:] == ("--from=cts", "--to=sta", "--plain") for args in runs)


@pytest.mark.parametrize("operation", ["fork", "patch"])
def test_local_sweep_rolls_back_after_mid_sweep_failure(local_sweep, operation):
    manifest, runner, call = local_sweep
    before = json.loads(manifest.read_text())
    runner.side_effect = _mock_creation(manifest, fail_at=(_TARGETS[1], operation))
    error, result = call("ecc_sweep_create", {**_PLAN, "runImmediately": True})
    assert error and f"injected {operation} failure" in result["error"]
    assert json.loads(manifest.read_text()) == before
    assert sorted(path.name for path in manifest.parent.iterdir()) == ["base", "project.json"]
    assert all(invocation.args[0] != "run" for invocation in runner.call_args_list)


@pytest.mark.parametrize(
    ("changes", "policy", "message"),
    [
        ({"prefix": "sweep"}, "candidate", "cand_"),
        ({}, "read-only", "requires the candidate policy"),
        (
            {"variants": [{"sets": []}, {"suffix": "v1", "sets": []}]},
            "candidate",
            "Duplicate target",
        ),
        ({"variants": [{"sets": []}, {"sets": ["cts.max_fanout="]}]}, "candidate", "key=value"),
        ({"prefix": "cand_" + "a" * 59}, "candidate", "Invalid workspace ID"),
    ],
)
def test_local_sweep_rejects_invalid_plans_before_mutation(local_sweep, changes, policy, message):
    _, runner, call = local_sweep
    error, result = call("ecc_sweep_create", {**_PLAN, **changes}, policy)
    assert error and message in result["error"]
    runner.assert_not_called()


def _snapshot(root: Path, workspace: str, state: str, measures: dict):
    home = root / workspace / "home"
    home.mkdir(parents=True)
    metrics = [
        {"id": metric_id, "unit": unit, "value": value}
        for (metric_id, unit), value in measures.items()
    ]
    (home / "engineering-snapshot.json").write_text(
        json.dumps(
            {
                "schemaVersion": 6,
                "workspaceId": workspace,
                "workspaceRevision": 2,
                "flow": {"steps": [{"name": "sta", "tool": "ecc", "state": state}]},
                "metrics": metrics,
            }
        )
    )


def test_local_sweep_compares_committed_snapshots_and_parameter_diffs(local_sweep):
    manifest, runner, call = local_sweep
    baseline = {
        ("sta_setup_wns", "ns"): -0.5,
        ("sta_setup_tns", "ns"): -15,
        ("core_area", "um^2"): 120,
        ("core_utilization", "ratio"): 0.65,
        ("drc_count", "count"): 2,
        ("lvs_count", "count"): 0,
        ("route_wirelength", "um"): 1000,
    }
    _snapshot(manifest.parent, "base", "Success", baseline)
    _snapshot(manifest.parent, "cand_fast", "Success", {**baseline, ("sta_setup_wns", "ns"): -0.25})
    _snapshot(manifest.parent, "cand_failed", "Incomplete", {})
    manifest.write_text(
        json.dumps(
            {
                "workspaces": [
                    {"workspace_id": name, "workspace_path": name}
                    for name in ("base", "cand_fast", "cand_failed")
                ]
            }
        )
    )
    runner.side_effect = [
        [{"param": "cts.max_fanout", "value": 10, "baseline": 8}],
        [{"param": "cts.max_fanout", "value": 12, "baseline": 8}],
        [{"diff_status": "clean"}],
    ]
    error, report = call(
        "ecc_sweep_compare",
        {"workspaceId": "base", "candidateIds": ["cand_fast", "cand_failed"]},
        "read-only",
    )
    assert not error
    assert report["baseline"] == {
        "workspaceId": "base",
        "status": "succeeded",
        "failedStep": None,
        "metrics": {
            "wnsNs": -0.5,
            "tnsNs": -15,
            "coreAreaUm2": 120,
            "utilization": 0.65,
            "drcCount": 2,
            "lvsClean": True,
            "wirelengthUm": 1000,
        },
    }
    fast, failed = report["candidates"]
    assert (fast["workspaceId"], fast["rank"], fast["paramDiffs"]) == (
        "cand_fast",
        1,
        [{"param": "cts.max_fanout", "baseline": "10", "candidate": "12"}],
    )
    assert (failed["status"], failed["failedStep"], failed["paramDiffs"]) == (
        "failed",
        "sta",
        [{"param": "cts.max_fanout", "baseline": "10", "candidate": "8"}],
    )
    assert report["recommendedCandidateId"] == "cand_fast"
    assert [invocation.args[5] for invocation in runner.call_args_list] == [
        "base",
        "cand_fast",
        "cand_failed",
    ]
