#!/usr/bin/env python

from pathlib import Path

import pytest

from chipcompiler.data import Workspace
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.sta_artifacts import (
    discard_sta_run_outputs,
    discard_sta_step_artifacts,
    publish_sta_artifacts,
)


@pytest.mark.parametrize("startup", [True, False])
def test_discard_sta_step_artifacts_preserves_diagnostics_on_failure(tmp_path, startup):
    step = build_step(Workspace(directory=tmp_path), "sta", None, None)
    build_step_space(step)
    root = step.directory
    assert root is not None
    for folder in ("report", "feature"):
        corner = root / folder / "REMOVED_125" / "RCworst"
        corner.mkdir(parents=True)
        (corner / "qor_summary.json").touch()
    for filename in (
        "report/sta.rpt",
        "report/gcd.sdf.gz",
        "feature/sta.step.json",
        "feature/sta.db.json",
        "feature/paths.gdisplay",
        "analysis/qor_metrics.json",
        "analysis/qor_summary.json",
        "analysis/qor_hotspots.json",
        "analysis/sta_timing_issues.json",
        "analysis/sta_statis.csv",
        "checklist.json",
        "log/sta-corner-12.log",
        "log/sta.log",
        "log/pw-corner-1.log",
        "report/notes.txt",
    ):
        (root / filename).write_text("diagnostic")

    discard_sta_step_artifacts(step, clear_corner_logs=startup)

    assert list((root / "report").iterdir()) == [root / "report/notes.txt"]
    assert not any((root / "feature").iterdir())
    assert not any((root / "analysis").iterdir())
    assert not (root / "checklist.json").exists()
    logs = {"sta.log", "pw-corner-1.log"}
    if not startup:
        logs.add("sta-corner-12.log")
    assert {p.name: p.read_text() for p in (root / "log").iterdir()} == dict.fromkeys(
        logs, "diagnostic"
    )


def test_sta_cleanup_does_not_follow_linked_directories(tmp_path):
    step = build_step(Workspace(directory=tmp_path), "sta", None, None)
    root = step.directory
    assert root is not None
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("report", "feature", "analysis", "log"):
        (root / name).symlink_to(outside)
    files = {"sta.db.json", "sta.step.json", "sta.rpt", "qor_summary.json", "sta-corner-1.log"}
    for name in files:
        (outside / name).touch()
    (root / "checklist.json").symlink_to(outside / "sta.step.json")

    discard_sta_step_artifacts(step, clear_corner_logs=True)

    assert {p.name for p in outside.iterdir()} == files
    assert (root / "checklist.json").is_symlink()


def _seed_sta_temp_outputs(work_dir: Path) -> None:
    timing_dir = work_dir / "timing_reporter"
    timing_dir.mkdir(parents=True)
    (timing_dir / "qor_summary.rpt").write_text("report\n", encoding="utf-8")
    (timing_dir / "qor_summary.json").write_text("{}\n", encoding="utf-8")
    sdf_dir = work_dir / "sdf_writer"
    sdf_dir.mkdir(parents=True)
    (sdf_dir / "gcd.sdf").write_text("(DELAYFILE\n)\n", encoding="utf-8")


def test_discard_sta_run_outputs_clears_only_requested_modes(tmp_path):
    work_dir = tmp_path / "data" / "sta"
    _seed_sta_temp_outputs(work_dir)
    report_dir = tmp_path / "report"
    feature_dir = tmp_path / "feature"
    report_dir.mkdir()
    feature_dir.mkdir()
    stale_report = report_dir / "power.rpt"
    stale_report.write_text("previous report\n", encoding="utf-8")
    stale_sdf = report_dir / "gcd.sdf"
    stale_sdf.write_text("previous sdf\n", encoding="utf-8")
    (feature_dir / "qor_summary.json").write_text("stale\n", encoding="utf-8")
    (feature_dir / "power_summary.json").write_text("stale\n", encoding="utf-8")

    discard_sta_run_outputs(work_dir, report_dir, feature_dir, ("structured",))

    assert stale_report.read_text(encoding="utf-8") == "previous report\n"
    assert stale_sdf.read_text(encoding="utf-8") == "previous sdf\n"
    assert not any(feature_dir.iterdir())
    assert not any((work_dir / "timing_reporter").iterdir())
    assert not any((work_dir / "sdf_writer").iterdir())


def test_publish_sta_artifacts_splits_report_and_structured_artifacts(tmp_path):
    work_dir = tmp_path / "data" / "sta"
    _seed_sta_temp_outputs(work_dir)
    report_dir = tmp_path / "report"
    feature_dir = tmp_path / "feature"

    publish_sta_artifacts(work_dir, report_dir, feature_dir, ("report", "structured"))

    assert sorted(path.name for path in report_dir.iterdir()) == [
        "gcd.sdf.gz",
        "qor_summary.rpt",
    ]
    assert (feature_dir / "qor_summary.json").is_file()
    assert not any((work_dir / "timing_reporter").iterdir())
    assert not any((work_dir / "sdf_writer").iterdir())


def test_publish_sta_artifacts_rolls_back_when_publication_fails(tmp_path, monkeypatch):
    work_dir = tmp_path / "data" / "sta"
    _seed_sta_temp_outputs(work_dir)
    report_dir = tmp_path / "report"
    feature_dir = tmp_path / "feature"
    from chipcompiler.tools.ecc import sta_artifacts

    real_copy = sta_artifacts.copy_sta_artifact

    def fail_structured(source_path, destination_dir):
        if source_path.suffix == ".json":
            raise OSError("copy failed")
        return real_copy(source_path, destination_dir)

    monkeypatch.setattr("chipcompiler.tools.ecc.sta_artifacts.copy_sta_artifact", fail_structured)

    with pytest.raises(OSError, match="copy failed"):
        publish_sta_artifacts(work_dir, report_dir, feature_dir, ("report", "structured"))

    assert not any(report_dir.iterdir()) if report_dir.exists() else True
    assert not feature_dir.exists()
    # Scratch sources remain intact when publication rolls back mid-flight.
    assert (work_dir / "timing_reporter" / "qor_summary.rpt").is_file()
    assert (work_dir / "timing_reporter" / "qor_summary.json").is_file()
    assert (work_dir / "sdf_writer" / "gcd.sdf").is_file()
