"""Publication policy for iSTA run artifacts.

iSTA writes timing reports to ``<work_dir>/timing_reporter`` and the SDF to
``<work_dir>/sdf_writer``. Power reporting belongs to the separate iPW
``power_analysis`` step. This module validates the timing outputs and publishes
them to the per-corner report/feature directories.
"""

import os
import shutil
from pathlib import Path

STA_REQUIRED_STRUCTURED_FILENAMES = ("qor_summary.json",)


def copy_sta_artifact(source_path: Path, destination_dir: Path) -> None:
    destination_dir.mkdir(parents=True, exist_ok=True)
    target_path = destination_dir / source_path.name
    temporary_path = target_path.with_name(f".{target_path.name}.tmp")
    temporary_path.unlink(missing_ok=True)
    try:
        os.link(source_path, temporary_path)
    except OSError:
        shutil.copy2(source_path, temporary_path)
    temporary_path.replace(target_path)


def discard_sta_outputs(directory) -> None:
    # Remove every artifact an STA run publishes into a destination directory,
    # so a failed rerun cannot leave previous outputs visible as current.
    # Report names vary with iSTA's start_end_type config, hence the glob.
    root = Path(directory) if directory else None
    if root is None or not root.is_dir():
        return
    for pattern in ("*.rpt", "*.json", "*.sdf", "*.gdisplay"):
        for stale_path in root.glob(pattern):
            if stale_path.is_file():
                stale_path.unlink()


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
    if "report" in modes:
        if not report_paths:
            raise FileNotFoundError("iSTA did not produce requested text reports")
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
    try:
        if "report" in modes:
            report_root = Path(report_dir)
            for source_path in report_paths:
                copy_sta_artifact(source_path, report_root)
            for sdf_path in sdf_paths:
                copy_sta_artifact(sdf_path, report_root)
        if "structured" in modes:
            feature_root = Path(feature_dir)
            for source_path in structured_paths:
                copy_sta_artifact(source_path, feature_root)
    except Exception:
        # Publication is all-or-nothing: a partial set left behind by a
        # failed run must not remain visible as current artifacts.
        if "report" in modes:
            discard_sta_outputs(report_dir)
        if "structured" in modes:
            discard_sta_outputs(feature_dir)
        raise
