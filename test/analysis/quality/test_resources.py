"""An inherited step is one observation even when several branches reference it."""

import json
from dataclasses import replace

import pytest

from chipcompiler.analysis.quality.assessment import assess
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.report import Query, quality_report
from chipcompiler.analysis.quality.resources import distribution, history, preview_cost


def test_interpolated_distribution_is_permutation_invariant():
    expected = {"count": 4, "min": 2, "median": 6.0, "max": 18, "p90": 15.0}
    assert distribution([4, 2, 8, 18]) == distribution([2, 4, 18, 8]) == expected
    assert distribution([]) is None


def test_preview_cost_shows_coverage_and_preserves_unmeasured_steps():
    steps = [
        {"step": "alpha", "elapsedSeconds": 3, "peakRssMiB": 4},
        {"step": "beta", "elapsedSeconds": 7, "peakRssMiB": 20},
        {"step": "unmeasured", "elapsedSeconds": None, "peakRssMiB": None},
    ]
    assert preview_cost(["beta", "unmeasured", "alpha", "missing"], steps) == {
        "elapsedSeconds": 10,
        "peakRssMiB": 20,
        "coveredSteps": ["alpha", "beta"],
        "missingSteps": ["unmeasured", "missing"],
        "estimates": steps,
    }
    assert preview_cost(["unmeasured"], steps[2:]) == {
        "elapsedSeconds": None,
        "peakRssMiB": None,
        "coveredSteps": [],
        "missingSteps": ["unmeasured"],
        "estimates": steps[2:],
    }


@pytest.mark.parametrize(
    "missing",
    [
        {"sample_count": 0},
        {"method": "tool_peak"},
        {"evidence_complete": False},
        {"scope": "other_process"},
        {"process_tree_isolated": False},
        {"missed_processes": 1},
        {"peak_rss_bytes": True},
        {"peak_rss_bytes": -1},
        {"peak_rss_bytes": 0},
    ],
)
def test_incomplete_memory_never_falls_back_to_tool_or_host_values(chip_project, missing):
    root, add = chip_project
    ws = add()
    path = ws / "home/flow.json"
    flow = json.loads(path.read_bytes())
    step = flow["steps"][0]
    step["resource_observation"].update(missing)
    step["peak memory (mb)"] = 1024
    path.write_text(json.dumps(flow))
    sample = quality_report(root, Query("base"))["history"]["steps"][0]
    assert sample["currentPeakRssMiB"] is None and sample["peakRssMiB"] is None
    assert sample["currentSeconds"] == 3 and sample["elapsedSeconds"]["count"] == 1
    assert "rss_unavailable" in sample["conditions"]


def test_older_ledger_uses_runtime_without_inventing_memory(chip_project):
    root, add = chip_project
    ws = add()
    path = ws / "home/flow.json"
    flow = json.loads(path.read_bytes())
    step = flow["steps"][0]
    step.pop("resource_observation")
    step["runtime"] = "1:02:03.5"
    path.write_text(json.dumps(flow))
    sample = quality_report(root, Query("base"))["history"]["steps"][0]
    assert (sample["currentSeconds"], sample["currentPeakRssMiB"]) == (3723.5, None)
    assert "legacy_runtime" in sample["conditions"]


def test_mixed_earlier_worker_observation_is_excluded(chip_project):
    root, add = chip_project
    ws = add()
    path = ws / "home/flow.json"
    flow = json.loads(path.read_bytes())
    flow["steps"][0]["resource_observation"]["attempt_id"] = "other-attempt"
    path.write_text(json.dumps(flow))
    sample = quality_report(root, Query("base"))["history"]["steps"][0]
    assert sample["reference"] == "none" and sample["excluded"] == 1
    assert sample["elapsedSeconds"] is None and sample["peakRssMiB"] is None
    assert "attempt_mismatch" in sample["conditions"]


def test_compatible_branches_contribute_actual_unique_step_runs(chip_project, monkeypatch):
    root, add = chip_project
    add("sample_A", seconds=6, peak=73, attempt="one")
    add("inherited", seconds=6, peak=73, attempt="one")
    add("sample_B", seconds=12, peak=63, attempt="two")
    add("different_build", seconds=100000, peak=20000)
    monkeypatch.setattr(
        "chipcompiler.analysis.quality.resources.compatibility",
        lambda a, b: "incompatible" if b["workspaceId"] == "different_build" else "observational",
    )
    samples = quality_report(root, Query("sample_A"))["history"]["steps"][0]
    assert samples["sourceIds"] == ["sample_A", "sample_B"]
    assert samples["reference"] == "observational"
    assert samples["excluded"] == 2 and "reused_generation" in samples["conditions"]
    assert samples["elapsedSeconds"]["median"] == 9
    assert samples["peakRssMiB"]["max"] == 73


@pytest.mark.parametrize("preview", ["changed", "never_measured", None])
def test_forecast_uses_exact_effective_target_and_rejects_unrelated_duplicates(
    chip_project, monkeypatch, preview
):
    root, add = chip_project
    add("control", seconds=10, peak=100)
    add("repeat", seconds=12, peak=120)
    add("trial", seconds=100, peak=1000, attempt="trial")
    add("obsolete", seconds=500, peak=10000, attempt="trial")
    project = Project(root)
    selection = project.select("control", None, 3)
    active = assess(project.workspace("control"), details=True)
    others = [assess(project.workspace(key)) for key in selection.history]
    for item in [active, *others]:
        prefix = "changed" if item.ws.workspace_id in ("obsolete", "trial") else "same"
        item.settings = replace(
            item.settings,
            by_step={"synthesis": prefix},
            preview_by_step={"synthesis": preview} if preview else {},
        )
    active.parameters["preview"]["affected"] = ["synthesis"]
    monkeypatch.setattr(
        "chipcompiler.analysis.quality.resources.compatibility",
        lambda a, b: "incompatible" if b["workspaceId"] == "obsolete" else "observational",
    )
    report, cost = history(project, selection, active, others)
    prior = report["steps"][0]
    assert prior["sourceIds"] == ["control", "repeat"]
    assert prior["elapsedSeconds"]["median"] == 11
    trial = cost["estimates"][0]
    if preview == "changed":
        assert trial["matched"] and trial["sourceIds"] == ["trial"]
        assert (cost["elapsedSeconds"], cost["peakRssMiB"]) == (100, 1000)
    else:
        assert not trial["matched"]
        assert set(trial["sourceIds"]) == {"trial", "control", "repeat"}
        assert cost["elapsedSeconds"] == 12
        assert cost["peakRssMiB"] == pytest.approx(824)
