#!/usr/bin/env python

import json
from pathlib import Path

import pytest

from chipcompiler.data import Workspace
from chipcompiler.data.checklist import Checklist
from chipcompiler.engine.step.artifact_publication import publish_step_artifacts
from chipcompiler.tools.ecc.builder import build_step, build_step_config, build_step_space
from chipcompiler.tools.ecc.sta_artifacts import (
    STA_PUBLISHED_CORNERS_FILENAME,
    discard_sta_run_outputs,
    discard_sta_step_artifacts,
    publish_sta_artifacts,
    read_sta_published_corners,
    record_sta_published_corners,
    run_sta_attempt,
    sta_signoff_item_corners,
    stage_sta_evidence,
)
from test.tools.ecc.sta_requests import sta_config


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

    discard_sta_step_artifacts(sta_step, corners=["REMOVED_125/RCworst"], clear_corner_logs=startup)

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
        "report/notes_2026/review/baseline.sdf.gz",
        "feature/notes_2026/review/qor_summary.json",
        "report/MAX_125/review/qor_summary.rpt",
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
    record_sta_published_corners(sta_step, ["REMOVED_125/RCworst", "MIXED_125/RCworst"])

    def execute():
        assert not any((root / name).exists() for name in stale)
        _seed_files(root, current, "new")
        log.write_text("current diagnostics")
        return succeeded

    assert run_sta_attempt(sta_step, execute, corners=["MAX_125/RCworst"]) is succeeded
    assert not (root / "report/REMOVED_125/RCworst").exists()
    assert not (root / "feature/REMOVED_125").exists()
    contents = _file_contents(root)
    if succeeded:
        assert json.loads(contents.pop("feature/sta_published_corners.json")) == {
            "schema_version": 1,
            "corners": ["MAX_125/RCworst"],
        }
    assert contents == {
        **dict.fromkeys(diagnostics, "review"),
        **dict.fromkeys(current if succeeded else (), "new"),
        "log/sta-corner-0.log": "current diagnostics",
    }


@pytest.mark.parametrize(
    "filename, metadata, corners",
    [
        (
            "checklist.json",
            {"checklist": [{"evidence": [{"path": "sta_ecc/report/OLD/RC/qor_summary.rpt"}]}]},
            ["OLD/RC"],
        ),
        (
            "feature/sta.step.json",
            {
                "sta": {
                    "loaded_corners": ["LOADED/RC"],
                    "missing_corners": ["MISSING/RC"],
                    "signoff_metrics": {
                        "corners": [
                            {"sta_corner": "SIGNOFF/RC"},
                            {"summary_file": "/work/sta_ecc/feature/SUMMARY/RC/qor_summary.json"},
                        ]
                    },
                }
            },
            ["LOADED/RC", "MISSING/RC", "SIGNOFF/RC", "SUMMARY/RC"],
        ),
        (
            "analysis/sta_timing_issues.json",
            {
                "artifact_paths": [
                    {"corner": "TIMING/RC"},
                    {"report_dir": "report/REPORT/RC"},
                    {"feature_dir": "feature/FEATURE/RC"},
                ],
                "source_files": [r"feature\PATHS\RC\timing_paths.json"],
                "missing_corners": ["MISSING/RC"],
            },
            ["TIMING/RC", "REPORT/RC", "FEATURE/RC", "PATHS/RC", "MISSING/RC"],
        ),
        (
            "analysis/qor_metrics.json",
            {
                "metrics": [
                    {"corner": "METRIC/RC"},
                    {"source": {"path": "feature/SOURCE/RC/qor_summary.json"}},
                ]
            },
            ["METRIC/RC", "SOURCE/RC"],
        ),
    ],
)
def test_legacy_metadata_identifies_obsolete_corners(sta_step, filename, metadata, corners):
    root = sta_step.directory
    (root / filename).write_text(json.dumps(metadata))
    for corner in corners:
        _seed_files(root / "report" / corner, ("qor_summary.rpt",), "old")
        _seed_files(root / "feature" / corner, ("qor_summary.json",), "old")

    discard_sta_step_artifacts(sta_step)

    assert _file_contents(root) == {}
    assert not any(sta_step.report.dir.iterdir())
    assert not any(sta_step.feature.dir.iterdir())


def test_build_step_config_preserves_legacy_checklist_ownership(floorplan_workspace):
    workspace = floorplan_workspace
    step = build_step(workspace, "sta", None, None)
    build_step_space(step)
    assert step.directory is not None and step.checklist.path is not None
    path = "report/OLD_125/RCworst/qor_summary.rpt"
    _seed_files(step.directory, (path,), "old")
    Checklist(step.checklist.path).add("sta", "timing", "QoR", "pass", evidence={"path": path})

    build_step_config(workspace, step)

    assert path not in step.checklist.path.read_text()
    assert read_sta_published_corners(step.feature.dir) == (("OLD_125", "RCworst"),)
    discard_sta_step_artifacts(step, workspace=workspace)
    assert not (step.directory / "report/OLD_125").exists()


def test_failed_sta_rerun_preserves_the_accepted_generation(sta_step):
    from chipcompiler.storage.generation.store import GenerationStore

    root = sta_step.directory
    store = GenerationStore(root, "sta")
    corner = "MAX_125/RCworst"
    record_sta_published_corners(sta_step, [corner])
    files = (f"feature/{corner}/qor_summary.json", f"report/{corner}/qor_summary.rpt")
    _seed_files(root, files, "accepted")
    _seed_files(root, ("feature/REMOVED_125/Cbest/qor_summary.json",), "old")
    staging = store.prepare_staging("first")
    stage_sta_evidence(root, staging)
    assert set(_file_contents(staging)) == {*files, "feature/sta_published_corners.json"}
    accepted = store.commit_generation("first")
    assert not run_sta_attempt(sta_step, lambda: False, corners=["MIN_m40/Cbest"])
    assert store.read_head() == accepted.head
    sealed = root / ".generations/first"
    assert read_sta_published_corners(sealed / "feature") == (("MAX_125", "RCworst"),)
    assert all((sealed / path).read_text() == "accepted" for path in files)
    assert read_sta_published_corners(sta_step.feature.dir) is None


def test_second_attempt_cleans_only_previously_published_and_configured_corners(tmp_path, sta_step):
    workspace = Workspace(directory=tmp_path)
    config = tmp_path / "config/sta_ecc.json"
    config.parent.mkdir()
    root = sta_step.directory
    note = "report/notes_2026/review/baseline.sdf.gz"
    _seed_files(root, (note,), "review")

    def attempt(corner, rc):
        settings = sta_config(
            liberty=[{"corner": corner, "temperature": 125}], signoff=[{corner: [rc]}]
        )
        config.write_text(json.dumps(settings))

        def execute():
            assert not (root / "report/OLD_125").exists()
            assert read_sta_published_corners(sta_step.feature.dir) == ((f"{corner}_125", rc),)
            _seed_files(root, (f"report/{corner}_125/{rc}/qor_summary.rpt",), "new")
            return True

        assert run_sta_attempt(sta_step, execute, workspace=workspace)

    attempt("OLD", "RCworst")
    attempt("MAX", "Cworst")
    assert (root / note).read_text() == "review"
    assert (root / "report/MAX_125/Cworst/qor_summary.rpt").read_text() == "new"


def test_manifest_write_failure_prevents_execution(sta_step, monkeypatch):
    monkeypatch.setattr("chipcompiler.tools.ecc.sta_artifacts.json_write", lambda *_: False)
    with pytest.raises(OSError, match="manifest"):
        run_sta_attempt(sta_step, lambda: pytest.fail("must not execute"), corners=["MAX_125/RC"])


def test_one_shot_corners_survive_startup_recording_and_rollback(sta_step):
    path = sta_step.report.dir / "MAX_125/RCworst/qor_summary.rpt"
    _seed_files(path.parent, (path.name,), "old")

    def execute():
        assert not path.parent.exists()
        assert read_sta_published_corners(sta_step.feature.dir) == (("MAX_125", "RCworst"),)
        _seed_files(path.parent, (path.name,), "partial")
        return False

    corners = (c for c in ["MAX_125/RCworst"])
    assert not run_sta_attempt(sta_step, execute, corners=corners)
    assert _file_contents(sta_step.directory) == {}


def test_manifest_merges_valid_signoff_items_and_skips_incomplete_items(sta_step):
    items = [{}, {"corner": "MAX"}, {"corner": "FAST A", "temperature": -40, "rcx_corner": "R/C"}]
    record_sta_published_corners(sta_step, ["MAX_125/Cworst"])
    record_sta_published_corners(sta_step, sta_signoff_item_corners(items))
    assert read_sta_published_corners(sta_step.feature.dir) == (
        ("FAST_A_m40", "R_C"),
        ("MAX_125", "Cworst"),
    )


@pytest.mark.parametrize(
    "manifest",
    [[], {"schema_version": 2, "corners": []}, {"schema_version": 1, "corners": "MAX_125/RC"}],
)
def test_invalid_manifest_is_not_authoritative(sta_step, manifest):
    path = sta_step.feature.dir / STA_PUBLISHED_CORNERS_FILENAME
    path.write_text(json.dumps(manifest))
    assert read_sta_published_corners(sta_step.feature.dir) is None


def test_out_of_root_metadata_cannot_claim_or_record_corners(tmp_path, sta_step):
    external = tmp_path / "outside/sta.step.json"
    external.parent.mkdir()
    external.write_text(json.dumps({"sta": {"loaded_corners": ["notes_2026/review"]}}))
    sta_step.feature.step = external
    note = "notes_2026/review/qor_summary.rpt"
    _seed_files(sta_step.report.dir, (note,), "review")

    discard_sta_step_artifacts(sta_step)

    assert _file_contents(sta_step.report.dir) == {note: "review"}
    sta_step.feature.dir = external.parent
    with pytest.raises(OSError, match="feature directory"):
        record_sta_published_corners(sta_step, ["MAX_125/RCworst"])
    assert list(external.parent.iterdir()) == [external]


def test_invalid_corner_segments_and_traversal_do_not_claim_files(tmp_path, sta_step):
    paths = ("outside/qor_summary.rpt", "sta_ecc/report/notes_2026/review/qor_summary.rpt")
    _seed_files(tmp_path, paths, "review")
    invalid = ["../../outside", "../outside", "notes_2026/.", "a/b/c", "a\\b/c", "a/b\x00", 1]
    manifest = sta_step.feature.dir / STA_PUBLISHED_CORNERS_FILENAME
    manifest.write_text(json.dumps({"schema_version": 1, "corners": invalid}))
    sta_step.analysis.sta_timing_issues.write_text(
        json.dumps({"source_files": ["../../report/notes_2026/review/qor_summary.rpt"]})
    )
    assert read_sta_published_corners(sta_step.feature.dir) == ()
    discard_sta_step_artifacts(sta_step)
    assert _file_contents(tmp_path) == dict.fromkeys(paths, "review")


def test_symlinked_manifest_and_legacy_metadata_never_claim_ownership(tmp_path, sta_step):
    external = tmp_path / "external.json"
    external.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "corners": ["notes_2026/review"],
                "sta": {"loaded_corners": ["notes_2026/review"]},
                "metrics": [{"corner": "notes_2026/review"}],
                "missing_corners": ["notes_2026/review"],
                "checklist": [{"evidence": [{"path": "report/notes_2026/review"}]}],
            }
        )
    )
    links = [
        sta_step.feature.dir / STA_PUBLISHED_CORNERS_FILENAME,
        sta_step.feature.step,
        sta_step.analysis.sta_timing_issues,
        sta_step.analysis.qor_metrics,
        sta_step.checklist.path,
    ]
    for link in links:
        link.symlink_to(external)
    note = "notes_2026/review/qor_summary.rpt"
    _seed_files(sta_step.report.dir, (note,), "review")

    assert read_sta_published_corners(sta_step.feature.dir) is None
    discard_sta_step_artifacts(sta_step)
    with pytest.raises(OSError, match="symlink"):
        record_sta_published_corners(sta_step, ["MAX_125/RCworst"])
    assert all(link.is_symlink() for link in links)
    assert _file_contents(sta_step.report.dir) == {note: "review"}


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
    with pytest.raises(OSError, match="feature directory"):
        record_sta_published_corners(step, ["MAX_125/RCworst"])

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

    discard_sta_step_artifacts(sta_step, corners=["MAX_125/RCworst"], clear_corner_logs=True)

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
