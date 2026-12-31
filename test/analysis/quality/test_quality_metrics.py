"""Project metrics retain their measuring step and method."""

import json

import pytest

from chipcompiler.analysis.quality.assessment import assess
from chipcompiler.analysis.quality.comparison.goals import parse_goals
from chipcompiler.analysis.quality.comparison.provenance import unavailable
from chipcompiler.analysis.quality.measurements import POWER, measure
from chipcompiler.analysis.quality.project import Project
from chipcompiler.analysis.quality.report import Query, quality_report
from chipcompiler.data.types import ToolName


def measured_step(workspace, step, items):
    path = workspace / f"result-{step}" / "analysis/qor_metrics.json"
    values = json.loads(path.read_text())
    values["metrics"] = [
        {"id": key, "value": value, "unit": unit, "scope": step} for key, value, unit in items
    ]
    path.write_text(json.dumps(values))


def test_active_area_precedes_filler_and_survives_later_signoff(chip_project):
    root, add = chip_project
    workspace = add(steps=("placement", "routing", "filler", "power_analysis"))
    measured_step(
        workspace, "placement", [("std_cell_area", 20, "um^2"), ("std_cell_count", 4, "count")]
    )
    measured_step(
        workspace, "routing", [("std_cell_area", 24, "um^2"), ("std_cell_count", 7, "count")]
    )
    measured_step(
        workspace, "filler", [("std_cell_area", 50, "um^2"), ("std_cell_count", 15, "count")]
    )
    measured_step(workspace, "power_analysis", [(POWER, 40.007, "uW")])
    report = quality_report(root, Query("base", objectives=("active_std_cell_area",)))
    assert report["metrics"] == {
        "active_std_cell_area": 24,
        "active_std_cell_count": 7,
        POWER: 40.007,
    }
    measured_step(workspace, "routing", [("std_cell_area", 23, "um^2")])
    data = measure(Project(root).workspace("base"))
    assert data.metric_sources["active_std_cell_area"] == "routing/routing"
    assert "active_std_cell_count" not in data.values


def test_active_measurements_from_distinct_stages_have_no_delta(chip_project):
    root, add = chip_project
    for key, step in (("early", "cts"), ("final", "routing")):
        ws = add(key, steps=(step,))
        measured_step(ws, step, [("std_cell_area", 42, "um^2")])

    project = Project(root)
    early = assess(project.workspace("early")).sample
    final = assess(project.workspace("final")).sample
    assert unavailable(early, final)["active_std_cell_area"] == "metric_context_changed"


@pytest.mark.parametrize(
    ("name", "tool", "prefix"),
    [
        ("placement", ToolName.PLACEOPT, "placement"),
        ("cts", ToolName.PLACEOPT, "cts"),
        ("routing", ToolName.PLACEOPT, "routing"),
        ("routing", "custom", None),
        ("timing_optimization", "sizer", "sizer"),
        ("timing_optimization", "custom", None),
    ],
)
def test_tool_actions_are_descriptive_only(chip_project, name, tool, prefix):
    root, add = chip_project
    ws = add(steps=(name,))
    for doc in (
        "home/flow.json",
        f"result-{name}/state.json",
        f"result-{name}/analysis/qor_metrics.json",
    ):
        path = ws / doc
        data = json.loads(path.read_text())
        row = data["steps"][0] if "steps" in data else data
        row["tool"] = tool
        path.write_text(json.dumps(data))
    measured_step(
        ws,
        name,
        [
            (name + "_added_instances", 6, "count"),
            (name + "_removed_instances", 0, "count"),
            (name + "_changed_masters", 7, "count"),
        ],
    )
    metrics = measure(Project(root).workspace("base"))
    assert metrics.values == (
        {
            f"{prefix}_added_instances": 6,
            f"{prefix}_removed_instances": 0,
            f"{prefix}_changed_masters": 7,
        }
        if prefix
        else {}
    )
    with pytest.raises(ValueError):
        parse_goals([f"{prefix or name}_added_instances"], [])


def test_wrong_units_count_and_power_cannot_supply_a_measurement(chip_project):
    root, add = chip_project
    ws = add(steps=("routing", "power_analysis"))
    measured_step(
        ws,
        "routing",
        [("std_cell_area", 12, "mm^2"), ("std_cell_count", -1, "count"), (POWER, 123, "uW")],
    )
    measured_step(ws, "power_analysis", [(POWER, -1, "uW")])
    report = quality_report(root, Query("base"))
    assert report["metrics"] == {}
    assert "metric_invalid" in {issue["code"] for issue in report["issues"]}
