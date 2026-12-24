#!/usr/bin/env python

from pathlib import Path

import pytest

from chipcompiler.data import Workspace
from chipcompiler.engine.step.artifact_publication import publish_step_artifacts
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.sta_artifacts import (
    discard_sta_run_outputs,
    discard_sta_step_artifacts,
    publish_sta_artifacts,
    run_sta_attempt,
)


@pytest.fixture
def sta_step(tmp_path):
    step = build_step(Workspace(directory=tmp_path), "sta", None, None)
    build_step_space(step)
    return step


def _seed_files(root: Path, names: tuple[str, ...], content: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _file_contents(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("startup", [True, False])
def test_discard_sta_step_artifacts_preserves_diagnostics_on_failure(sta_step, startup):
    root = sta_step.directory
    stale = (
        "report/sta.rpt",
        "report/sta.db.rpt",
        "report/REMOVED_125/RCworst/qor_summary.rpt",
        "report/REMOVED_125/RCworst/timing_min_in2reg.rpt",
        "report/REMOVED_125/RCworst/timing_max.rpt",
        "report/REMOVED_125/RCworst/gcd.sdf.gz",
        "feature/sta.step.json",
        "feature/sta.db.json",
        "feature/sta.map.json",
        "feature/REMOVED_125/RCworst/qor_summary.json",
        "feature/REMOVED_125/RCworst/timing_paths.json",
        "feature/REMOVED_125/RCworst/paths.gdisplay",
        "feature/sta/timing.rpt.json.gz",
        "feature/sta/wire_paths/path.json.gz",
        "analysis/qor_metrics.json",
        "analysis/qor_summary.json",
        "analysis/qor_hotspots.json",
        "analysis/sta_timing_issues.json",
        "analysis/sta_statis.csv",
        "checklist.json",
    )
    diagnostics = (
        "log/sta.log",
        "log/pw-corner-1.log",
        "report/notes.txt",
        "report/notes.json",
        "feature/notes.json",
        "analysis/notes.txt",
    )
    corner_log = "log/sta-corner-12.log"
    _seed_files(root, stale, "old")
    _seed_files(root, (*diagnostics, corner_log), "diagnostic")

    discard_sta_step_artifacts(sta_step, clear_corner_logs=startup)

    expected = diagnostics if startup else (*diagnostics, corner_log)
    assert _file_contents(root) == dict.fromkeys(expected, "diagnostic")
    for name in ("report/REMOVED_125", "feature/REMOVED_125", "feature/sta"):
        assert not (root / name).exists()


@pytest.mark.parametrize("succeeded", [True, False])
def test_run_sta_attempt_preserves_unrelated_nested_files_next_to_removed_corner(
    sta_step, succeeded
):
    root = sta_step.directory
    diagnostics = (
        "report/notes/review/README.md",
        "report/notes/review/timing_comparison.rpt",
        "report/notes/review/timing_max_comparison.rpt",
        "report/notes/review/baseline.sdf.gz",
        "report/notes/review/qor_summary.rpt",
        "feature/notes/review/README.md",
        "feature/notes/review/custom.json",
        "feature/notes/review/qor_summary.json",
        "analysis/review/README.md",
        "report/REMOVED_125/notes/README.md",
        "report/MIXED_125/RCworst/comparison.rpt",
        "report/MIXED_125/RCworst/timing_max_comparison.rpt",
        "feature/MIXED_125/RCworst/custom.json",
    )
    stale = (
        "report/REMOVED_125/RCworst/qor_summary.rpt",
        "feature/REMOVED_125/RCworst/qor_summary.json",
        "report/MIXED_125/RCworst/qor_summary.rpt",
        "feature/MIXED_125/RCworst/qor_summary.json",
    )
    current = ("report/MAX_125/RCworst/qor_summary.rpt", "feature/MAX_125/RCworst/qor_summary.json")
    log = root / "log/sta-corner-0.log"
    _seed_files(root, diagnostics, "review")
    _seed_files(root, stale, "old")

    def execute():
        assert not any((root / name).exists() for name in stale)
        _seed_files(root, current, "new")
        log.write_text("current diagnostics")
        return succeeded

    assert run_sta_attempt(sta_step, execute) is succeeded
    assert not (root / "report/REMOVED_125/RCworst").exists()
    assert not (root / "feature/REMOVED_125").exists()
    assert _file_contents(root) == {
        **dict.fromkeys(diagnostics, "review"),
        **dict.fromkeys(current if succeeded else (), "new"),
        "log/sta-corner-0.log": "current diagnostics",
    }


def test_successful_sta_attempt_does_not_republish_stale_scratch_traces(sta_step):
    root = sta_step.directory
    scratch = root / "data/sta"
    _seed_files(scratch, ("timing.rpt.json", "wire_paths/path.json"), "old")

    def execute():
        assert not list(scratch.iterdir())
        return True

    assert run_sta_attempt(sta_step, execute)
    publish_step_artifacts(sta_step)
    assert not (root / "feature/sta").exists()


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


def test_sta_cleanup_skips_linked_corner_subdirectories_and_logs(tmp_path, sta_step):
    root = sta_step.directory
    outside = tmp_path / "outside"
    files = ("RCworst/qor_summary.rpt", "qor_summary.json", "sta-corner-0.log")
    _seed_files(outside, files, "external")
    (root / "feature/MAX_125").mkdir()
    links = {
        root / "report/MAX_125": outside,
        root / "feature/MAX_125/RCworst": outside,
        root / "log/sta-corner-0.log": outside / "sta-corner-0.log",
    }
    for link, target in links.items():
        link.symlink_to(target)

    discard_sta_step_artifacts(sta_step, clear_corner_logs=True)

    assert all(link.is_symlink() for link in links)
    assert all((outside / name).read_text() == "external" for name in files)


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


def test_discard_sta_run_outputs_preserves_unrelated_corner_files(tmp_path):
    report = tmp_path / "report/MAX_125/RCworst"
    feature = tmp_path / "feature/MAX_125/RCworst"
    _seed_files(report, ("qor_summary.rpt", "comparison.rpt"), "report")
    _seed_files(feature, ("qor_summary.json", "custom.json"), "feature")

    discard_sta_run_outputs(tmp_path / "data/sta", report, feature, ("report", "structured"))

    assert list(report.iterdir()) == [report / "comparison.rpt"]
    assert list(feature.iterdir()) == [feature / "custom.json"]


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

    (work_dir / "timing_reporter/native_extra.rpt").touch()
    _seed_files(report_dir, ("comparison.rpt",), "review")
    real_copy = sta_artifacts.copy_sta_artifact

    def fail_structured(source_path, destination_dir):
        if source_path.suffix == ".json":
            raise OSError("copy failed")
        return real_copy(source_path, destination_dir)

    monkeypatch.setattr("chipcompiler.tools.ecc.sta_artifacts.copy_sta_artifact", fail_structured)

    with pytest.raises(OSError, match="copy failed"):
        publish_sta_artifacts(work_dir, report_dir, feature_dir, ("report", "structured"))

    assert list(report_dir.iterdir()) == [report_dir / "comparison.rpt"]
    assert not feature_dir.exists()
    # Scratch sources remain intact when publication rolls back mid-flight.
    assert (work_dir / "timing_reporter" / "qor_summary.rpt").is_file()
    assert (work_dir / "timing_reporter" / "qor_summary.json").is_file()
    assert (work_dir / "sdf_writer" / "gcd.sdf").is_file()
