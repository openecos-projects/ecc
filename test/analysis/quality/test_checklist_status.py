"""The generated checklist, its snapshot and project history share one verdict."""

import json
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.report import Query, quality_report
from chipcompiler.data.checklist import (
    Checklist,
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
)
from chipcompiler.engine.snapshot.projection import checklist_projection


def _checklist(ws: Path, state: CheckState = CheckState.PASS) -> dict:
    item = ChecklistItem(
        "artifact.synthesis.present",
        "synthesis",
        "files",
        CheckOwner.CHECKLIST,
        CheckPolicy.BLOCK,
        state,
        "Synthesis output",
    )
    return Checklist.from_items(ws / "home/checklist.json", [item])


def _store(ws: Path, doc: dict, frozen: dict) -> None:
    (ws / "home/checklist.json").write_text(json.dumps(doc))
    path = ws / "home/engineering-snapshot.json"
    snapshot = json.loads(path.read_text())
    snapshot["checklist"] = frozen
    path.write_text(json.dumps(snapshot))


@pytest.mark.parametrize(
    ("saved", "snapshot_status"),
    [("ready", None), ("passed", None), ("passed", "ready"), ("ready", "passed")],
)
def test_passed_checklists_and_history_do_not_conflict(chip_project, saved, snapshot_status):
    root, add = chip_project
    ws = add()
    add("previous")  # Existing compact form without summary or frozen checklist.
    doc = _checklist(ws)
    doc["status"] = saved
    frozen = checklist_projection(doc)
    if snapshot_status:
        frozen["status"] = snapshot_status
    _store(ws, doc, frozen)

    report = quality_report(root, Query("base"))
    assert report["states"] == {
        "execution": "completed",
        "gate": "passed",
        "evidence": "complete",
        "delivery": "pending",
        "eligibility": "review",
    }
    points = report["comparison"]["points"]
    assert {row["workspaceId"] for row in points} == {"base", "previous"}
    for row in points:
        assert {"evidence_conflict", "eligibility_excluded"}.isdisjoint(row["reasons"])


@pytest.mark.parametrize("source", ["status", "count", "snapshot", "snapshot_keys", "status_only"])
def test_checklist_disagreements_still_exclude_history(chip_project, source):
    root, add = chip_project
    ws = add()
    doc = _checklist(ws)
    frozen = checklist_projection(doc)
    if source == "status":
        doc["status"] = "attention"
    elif source == "count":
        doc["summary"]["passed"] += 1
    elif source == "snapshot":
        frozen["status"] = "blocked"
    elif source == "status_only":
        frozen = {"status": "blocked"}
    else:
        frozen["items"][0]["id"] = "artifact.synthesis.other"
    _store(ws, doc, frozen)

    report = quality_report(root, Query("base"))
    assert "checklist_conflict" in {issue["code"] for issue in report["issues"]}
    assert report["states"]["evidence"] == "conflict"
    assert report["states"]["eligibility"] == "excluded"


@pytest.mark.parametrize("missing", ["file", "status", "summary_count", "row", "row_field"])
def test_incomplete_checklist_is_not_a_contradiction(chip_project, missing):
    root, add = chip_project
    ws = add()
    doc = _checklist(ws)
    frozen = checklist_projection(doc)
    if missing == "status":
        del doc["status"]
    elif missing == "summary_count":
        del doc["summary"]["passed"]
    elif missing == "row":
        doc["checklist"] = []
    elif missing == "row_field":
        del doc["checklist"][0]["blocked"]
    _store(ws, doc, frozen)
    if missing == "file":
        (ws / "home/checklist.json").unlink()

    report = quality_report(root, Query("base"))
    assert report["states"]["gate"] == "unknown"
    assert report["states"]["evidence"] == "partial"
    assert report["states"]["eligibility"] != "candidate"


def test_incomplete_checklist_keeps_readable_blocker(chip_project):
    root, add = chip_project
    ws = add()
    doc = _checklist(ws, CheckState.FAILED)
    frozen = checklist_projection(doc)
    doc["checklist"].append(None)
    _store(ws, doc, frozen)

    report = quality_report(root, Query("base"))
    assert report["states"]["gate"] == "blocked"
    assert report["states"]["evidence"] == "partial"
    assert report["states"]["eligibility"] == "excluded"
