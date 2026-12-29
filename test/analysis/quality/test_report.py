import hashlib
import json
from pathlib import Path

import pytest

from chipcompiler.analysis.quality.files import ArtifactTree
from chipcompiler.analysis.quality.project import Project, QualityError
from chipcompiler.analysis.quality.reader import Workspace
from chipcompiler.analysis.quality.report import Query, quality_report


def _tree(root: Path) -> dict:
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in root.rglob("*")
        if p.is_file()
    }


def test_single_history_budget_and_read_only_report(chip_project):
    root, add = chip_project
    add()
    initial = _tree(root)
    report = quality_report(root, Query("base"))
    assert _tree(root) == initial
    assert not (root / "analysis").exists()
    assert report["scope"]["requestedSteps"] == ["synthesis"]
    assert report["history"]["index"] == {"status": "absent", "bytes": 0, "matched": 0, "stored": 0}
    assert report["history"]["steps"] == [
        {
            "step": "synthesis",
            "tool": "solver",
            "currentSeconds": 3,
            "currentPeakRssMiB": 11,
            "elapsedSeconds": {"count": 1, "min": 3, "max": 3, "median": 3, "p90": 3},
            "peakRssMiB": {"count": 1, "min": 11, "max": 11, "median": 11, "p90": 11},
            "sourceIds": ["base"],
            "failed": 0,
            "excluded": 0,
            "reference": "same_settings",
            "conditions": ["concurrency_unknown", "sampled_process_rss", "single_observation"],
        },
    ]
    assert report["comparison"]["experiments"] == []
    assert report["states"]["eligibility"] != "candidate"
    wire = json.dumps(report, allow_nan=False)
    assert str(root) not in wire and "private-host" not in wire


def test_index_is_optional_bounded_and_refreshes_only_by_explicit_request(chip_project):
    root, add = chip_project
    ws = add()
    initial = _tree(ws)
    query = Query("base")
    saved = quality_report(root, query, refresh_index=True)
    path = root / "analysis/ecc-quality-index.v1.json"
    index_bytes = path.read_bytes()
    assert b"private-host" not in index_bytes
    assert str(root).encode() not in index_bytes
    assert 0 < len(index_bytes) < 4 * 1024 * 1024
    assert saved["history"]["index"] == {
        "status": "current",
        "matched": 1,
        "stored": 1,
        "bytes": len(index_bytes),
    }
    assert quality_report(root, query) == saved
    assert _tree(ws) == initial
    changed = ws / "result-synthesis/analysis/qor_metrics.json"
    doc = json.loads(changed.read_bytes())
    doc["metrics"][0]["value"] = 0
    changed.write_text(json.dumps(doc))
    updated = quality_report(root, query)
    assert updated["history"]["index"]["status"] == "stale"
    assert updated["metrics"]["die_area"] == 0
    assert saved["metrics"]["die_area"] == 600
    assert path.read_bytes() == index_bytes
    assert quality_report(root, query, refresh_index=True)["history"]["index"]["matched"] == 1
    assert path.read_bytes() != index_bytes
    extra = root / "analysis/user.json"
    extra.write_text("keep")
    assert quality_report(root, query, clear_index=True)["history"]["index"]["status"] == "absent"
    assert not path.exists() and extra.read_text() == "keep"


@pytest.mark.parametrize("case", ["link", "folder_link", "broken", "foreign"])
def test_untrusted_indexes_are_never_used_or_overwritten(chip_project, case):
    root, add = chip_project
    add()
    outside = root.parent / "other"
    outside.mkdir()
    path = root / "analysis/ecc-quality-index.v1.json"
    source = outside / path.name
    source.write_text('{"records":[{"workspaceId":"private-neighbor"}]}')
    if case == "folder_link":
        path.parent.symlink_to(outside, target_is_directory=True)
    else:
        path.parent.mkdir()
        if case == "link":
            path.symlink_to(source)
        else:
            path.write_text(source.read_text() if case == "foreign" else "{")
    original = _tree(root.parent)
    report = quality_report(root, Query("base"))
    assert "private-neighbor" not in json.dumps(report)
    assert report["history"]["index"]["status"] in ("invalid", "absent")
    with pytest.raises(QualityError):
        quality_report(root, Query("base"), refresh_index=True)
    assert _tree(root.parent) == original


def test_use_only_declared_siblings_and_select_explicit_baseline_first(chip_project):
    root, add = chip_project
    add("before")
    add("current", source="parent")
    add("parent")
    add("newest")
    report = quality_report(root, Query("current", compare="before", history_limit=1))
    history = report["history"]
    assert [r["workspaceId"] for r in history["workspaces"]] == ["current", "before"]
    assert history["total"] == 4 and history["truncated"]
    assert report["comparison"]["baselineId"] == "before"
    second = quality_report(root, Query("current", history_limit=1))
    assert [r["workspaceId"] for r in second["history"]["workspaces"]] == ["current", "parent"]


@pytest.mark.parametrize(
    "case", ["external", "alias", "traversal", "duplicate", "archived", "symlink"]
)
def test_invalid_sibling_is_skipped_and_cannot_be_forced(chip_project, case):
    root, add = chip_project
    add("a", source="b")
    sibling = add("b")
    manifest = root / "project.json"
    data = json.loads(manifest.read_bytes())
    item = data["workspaces"][1]
    if case == "external":
        item["workspace_path"] = str(root.parent / "b")
    elif case == "alias":
        item["workspace_path"] = "a"
    elif case == "traversal":
        item["workspace_path"] = "../b"
    elif case == "duplicate":
        data["workspaces"].append(item)
    elif case == "archived":
        item["status"] = "archived"
    else:
        target = sibling.rename(root.parent / "b")
        sibling.symlink_to(target, target_is_directory=True)
    manifest.write_text(json.dumps(data))
    report = quality_report(root, Query("a"))
    rows = report["history"]["workspaces"]
    assert len(rows) == 1 and rows[0]["sourceWorkspaceId"] is None
    with pytest.raises(QualityError):
        quality_report(root, Query("a", compare="b"))


def test_no_recovery_on_in_progress_import(chip_project):
    root, add = chip_project
    add()
    journal = root / ".ecc-import-journal.json"
    journal.write_text("{}")
    with pytest.raises(QualityError) as err:
        quality_report(root, Query("base"))
    assert err.value.code == "QUALITY_STALE" and journal.read_text() == "{}"


@pytest.mark.parametrize("change", ["revision", "project", "source"])
def test_changed_generation_drops_entire_query_and_never_publishes(
    chip_project, monkeypatch, change
):
    root, add = chip_project
    add()
    if change != "revision":
        real = ArtifactTree.unchanged

        def replace(tree):
            if isinstance(tree, Project) and change == "project":
                (root / "project.json").write_text("{}")
            if isinstance(tree, Workspace) and change == "source":
                (tree.path / "home/flow.json").write_text("{}")
            return real(tree)

        monkeypatch.setattr(ArtifactTree, "unchanged", replace)
    with pytest.raises(QualityError) as err:
        quality_report(
            root,
            Query("base", expected_revision=1 if change == "revision" else 2),
            refresh_index=True,
        )
    assert err.value.code == "QUALITY_STALE"
    assert not (root / "analysis").exists()


@pytest.mark.parametrize("change", ["resource", "eda", "schema", "revision"])
def test_index_digest_tracks_measurement_and_environment_changes(chip_project, change):
    root, add = chip_project
    ws = add()
    query = Query("base")
    quality_report(root, query, refresh_index=True)
    path = ws / "home/flow.json"
    data = json.loads(path.read_text())
    if change == "resource":
        data["steps"][0]["resource_observation"]["host_id"] = "another-host"
    elif change == "eda":
        data["ecc_version"] = "next-release"
    elif change == "schema":
        path = root / "analysis/ecc-quality-index.v1.json"
        data = json.loads(path.read_text())
        data["analysisVersion"] = "future"
    else:
        path = ws / "home/engineering-snapshot.json"
        data = json.loads(path.read_text())
        data["workspaceRevision"] += 1
    path.write_text(json.dumps(data))
    report = quality_report(root, query)
    assert report["history"]["index"]["status"] == "stale"
    assert "another-host" not in json.dumps(report)
    assert (
        quality_report(root, query, refresh_index=True)["history"]["index"]["status"] == "current"
    )
