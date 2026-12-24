"""Publication policy for iSTA run artifacts.

iSTA writes timing reports to ``<work_dir>/timing_reporter`` and the SDF to
``<work_dir>/sdf_writer``. Power reporting belongs to the separate iPW
``power_analysis`` step. This module validates the timing outputs and publishes
them to the per-corner report/feature directories.
"""

import os
import shutil
from collections.abc import Callable
from pathlib import Path

from chipcompiler.data import WorkspaceStep
from chipcompiler.utility.compressed_io import (
    compress_file_atomic,
    link_or_copy_atomic,
)

STA_REQUIRED_STRUCTURED_FILENAMES = ("qor_summary.json",)


def copy_sta_artifact(source_path: Path, destination_dir: Path) -> None:
    link_or_copy_atomic(source_path, destination_dir / source_path.name)


def discard_sta_outputs(directory) -> None:
    # Remove every artifact an STA run publishes into a destination directory,
    # so a failed rerun cannot leave previous outputs visible as current.
    # Report names vary with iSTA's start_end_type config, hence the glob.
    root = Path(directory) if directory else None
    if root is None or not root.is_dir():
        return
    for pattern in ("*.rpt", "*.json", "*.sdf", "*.sdf.gz", "*.gdisplay"):
        for stale_path in root.glob(pattern):
            if stale_path.is_file():
                stale_path.unlink()


def discard_sta_step_artifacts(step: WorkspaceStep, *, clear_corner_logs: bool = False) -> None:
    """Discard published results, including corners no longer in the signoff set."""
    for root in (step.report.dir, step.feature.dir):
        if not root or root.is_symlink() or not root.is_dir():
            continue
        discard_sta_outputs(root)
        for child in root.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)

    for path in (
        getattr(step.feature, "step", None),
        getattr(step.feature, "db", None),
        getattr(getattr(step, "checklist", None), "path", None),
    ):
        if path and not path.parent.is_symlink() and not path.is_symlink():
            path.unlink(missing_ok=True)

    analysis = step.analysis.dir
    if analysis and not analysis.is_symlink():
        for path in analysis.glob("*"):
            if not path.is_symlink() and path.is_file():
                path.unlink()

    if clear_corner_logs:
        log_dir = getattr(getattr(step, "log", None), "dir", None)
        if log_dir and not log_dir.is_symlink():
            for path in log_dir.glob("sta-corner-*.log"):
                if path.is_file():
                    path.unlink()


def run_sta_attempt(step: WorkspaceStep, execute: Callable[[], bool]) -> bool:
    """Publish results only on success, but keep this attempt's diagnostic logs."""
    discard_sta_step_artifacts(step, clear_corner_logs=True)
    succeeded = False
    try:
        succeeded = execute()
        return succeeded
    finally:
        if not succeeded:
            discard_sta_step_artifacts(step, clear_corner_logs=False)


def discard_sta_run_outputs(work_dir, report_dir, feature_dir, modes) -> None:
    # Invalidate every artifact the STA run can republish: stale temp outputs
    # must not mask a failed native run, and previously published copies must
    # not survive a failed rerun. Only destinations whose mode was requested
    # are cleared; unrequested modes are not republished and keep their copies.
    work_root = Path(work_dir)
    for temp_subdirectory in ("timing_reporter", "sdf_writer"):
        temp_dir = work_root / temp_subdirectory
        if temp_dir.is_dir():
            for stale_path in temp_dir.iterdir():
                if stale_path.is_file():
                    stale_path.unlink()
    if "report" in modes:
        discard_sta_outputs(report_dir)
    if "structured" in modes:
        discard_sta_outputs(feature_dir)


def publish_sta_artifacts(
    work_dir: str | os.PathLike[str],
    report_dir: str | os.PathLike[str],
    feature_dir: str | os.PathLike[str],
    modes: tuple[str, ...],
    *,
    output_sdf: bool = True,
) -> None:
    """Validate iSTA outputs under work_dir and copy them to the corner directories."""
    timing_report_dir = Path(work_dir) / "timing_reporter"
    if not timing_report_dir.is_dir():
        raise FileNotFoundError(
            f"iSTA timing reporter output directory does not exist: {timing_report_dir}"
        )

    source_paths = [path for path in timing_report_dir.iterdir() if path.is_file()]
    report_paths = [path for path in source_paths if path.suffix not in {".json", ".gdisplay"}]
    structured_paths = [path for path in source_paths if path.suffix in {".json", ".gdisplay"}]

    # Validate every requested mode before mutating any destination, so a
    # failed run cannot leave a partially updated artifact set behind.
    sdf_paths: list[Path] = []
    if "report" in modes and not report_paths:
        raise FileNotFoundError("iSTA did not produce requested text reports")
    if "report" in modes and output_sdf:
        sdf_paths = sorted((Path(work_dir) / "sdf_writer").glob("*.sdf"))
        if not sdf_paths:
            raise FileNotFoundError(
                f"iSTA did not produce an SDF file in {Path(work_dir) / 'sdf_writer'}"
            )
    if "structured" in modes:
        names = {path.name for path in structured_paths}
        missing = [name for name in STA_REQUIRED_STRUCTURED_FILENAMES if name not in names]
        if missing:
            raise FileNotFoundError(
                f"iSTA did not produce requested structured artifacts: {', '.join(missing)}"
            )
    published_sources: list[Path] = []
    try:
        if "report" in modes:
            report_root = Path(report_dir)
            for source_path in report_paths:
                copy_sta_artifact(source_path, report_root)
                published_sources.append(source_path)
            for sdf_path in sdf_paths:
                target = report_root / f"{sdf_path.name}.gz"
                compress_file_atomic(sdf_path, target, verify=True)
                published_sources.append(sdf_path)
        if "structured" in modes:
            feature_root = Path(feature_dir)
            for source_path in structured_paths:
                copy_sta_artifact(source_path, feature_root)
                published_sources.append(source_path)
    except Exception:
        # Publication is all-or-nothing: a partial set left behind by a
        # failed run must not remain visible as current artifacts, while the
        # native scratch sources remain intact for inspection.
        if "report" in modes:
            discard_sta_outputs(report_dir)
        if "structured" in modes:
            discard_sta_outputs(feature_dir)
        raise
    for source_path in published_sources:
        source_path.unlink(missing_ok=True)
