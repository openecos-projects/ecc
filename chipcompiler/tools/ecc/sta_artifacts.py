"""Publication policy for iSTA run artifacts.

iSTA writes timing reports to ``<work_dir>/timing_reporter`` and the SDF to
``<work_dir>/sdf_writer``. Power reporting belongs to the separate iPW
``power_analysis`` step. This module validates the timing outputs and publishes
them to the per-corner report/feature directories.
"""

import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from chipcompiler.data import StepEnum, WorkspaceStep
from chipcompiler.data.step.cleanup import (
    discard_step_analysis_and_checklist,
    unlink_owned_file,
    validated_step_subdir,
)
from chipcompiler.tools.ecc.sta_qor import (
    STA_POWER_REPORT_FILENAME,
    STA_POWER_SUMMARY_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
    STA_REPORT_FILENAMES,
    STA_TIMING_PATHS_FILENAME,
)
from chipcompiler.utility.compressed_io import (
    compress_file_atomic,
    link_or_copy_atomic,
)
from chipcompiler.utility.path import optional_path

STA_REQUIRED_STRUCTURED_FILENAMES = (STA_QOR_SUMMARY_FILENAME,)
_STA_CORNER_DIR_RE = re.compile(r"^.+_(?:m?\d+(?:p\d+)?|None)$")
_STA_REPORT_FILENAMES = frozenset(
    {
        *STA_REPORT_FILENAMES,
        "timing_max.rpt",
        "timing_min.rpt",
        "timing_min_in2out.rpt",
        "timing_min_in2reg.rpt",
        "timing_min_reg2out.rpt",
        "timing_min_reg2reg.rpt",
        STA_POWER_REPORT_FILENAME,
    }
)
_STA_STRUCTURED_FILENAMES = frozenset(
    {STA_QOR_SUMMARY_FILENAME, STA_TIMING_PATHS_FILENAME, STA_POWER_SUMMARY_FILENAME}
)


def copy_sta_artifact(source_path: Path, destination_dir: Path) -> None:
    link_or_copy_atomic(source_path, destination_dir / source_path.name)


def _is_sta_report_file(path: Path) -> bool:
    name = path.name
    return (
        not path.is_symlink()
        and path.is_file()
        and (name in _STA_REPORT_FILENAMES or name.endswith((".sdf", ".sdf.gz")))
    )


def _is_sta_structured_file(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and (path.name in _STA_STRUCTURED_FILENAMES or path.suffix == ".gdisplay")
    )


def discard_sta_outputs(directory) -> None:
    """Discard known STA outputs in an explicit destination, not user reports."""
    root = optional_path(directory)
    if root is None or root.is_symlink() or not root.is_dir():
        return
    for path in root.iterdir():
        if _is_sta_report_file(path) or _is_sta_structured_file(path):
            path.unlink()


def _rmdir_if_empty(directory: Path) -> bool:
    if directory.is_symlink():
        return False
    try:
        directory.rmdir()
        return True
    except OSError:
        return False


def _subdirectories(root: Path) -> Iterator[Path]:
    for child in root.iterdir():
        if not child.is_symlink() and child.is_dir():
            yield child


def _discard_corner_files(root: Path, is_owned: Callable[[Path], bool]) -> None:
    for corner_dir in _subdirectories(root):
        if not _STA_CORNER_DIR_RE.fullmatch(corner_dir.name):
            continue
        for rc_dir in _subdirectories(corner_dir):
            artifacts = [path for path in rc_dir.iterdir() if is_owned(path)]
            for path in artifacts:
                path.unlink()
            if artifacts and _rmdir_if_empty(rc_dir):
                _rmdir_if_empty(corner_dir)


def _discard_legacy_traces(directory: Path, *, archived: bool) -> None:
    # The engine archives serial scratch traces with their relative paths intact.
    suffix = ".json.gz" if archived else ".json"
    for path in directory.glob(f"*.rpt{suffix}"):
        unlink_owned_file(path)
    wire_paths = validated_step_subdir(directory / "wire_paths", directory)
    if wire_paths is not None:
        for path in wire_paths.glob(f"*{suffix}"):
            unlink_owned_file(path)
        _rmdir_if_empty(wire_paths)
    if archived:
        _rmdir_if_empty(directory)


def _discard_sta_startup_files(step: WorkspaceStep, step_root: Path | None) -> None:
    log_dir = validated_step_subdir(getattr(getattr(step, "log", None), "dir", None), step_root)
    if log_dir is not None:
        for path in log_dir.glob("sta-corner-*.log"):
            unlink_owned_file(path)

    # Otherwise a parallel run could republish scratch traces from an earlier serial run.
    data = getattr(step, "data", None)
    data_dir = validated_step_subdir(getattr(data, "dir", None), step_root)
    if data_dir is not None:
        steps = getattr(data, "steps", None) or {}
        scratch = validated_step_subdir(steps.get(StepEnum.STA.value) or data_dir / "sta", data_dir)
        if scratch is not None:
            _discard_legacy_traces(scratch, archived=False)


def discard_sta_step_artifacts(step: WorkspaceStep, *, clear_corner_logs: bool = False) -> None:
    """Discard published results, including corners no longer in the signoff set."""
    step_root = optional_path(getattr(step, "directory", None))
    if step_root is not None and step_root.is_symlink():
        return

    report_dir = validated_step_subdir(step.report.dir, step_root)
    if report_dir is not None:
        for name in ("db", "step"):
            unlink_owned_file(getattr(step.report, name, None), expected_parent=report_dir)
        _discard_corner_files(report_dir, _is_sta_report_file)

    feature_dir = validated_step_subdir(step.feature.dir, step_root)
    if feature_dir is not None:
        for name in ("db", "step", "map"):
            unlink_owned_file(getattr(step.feature, name, None), expected_parent=feature_dir)
        archive = validated_step_subdir(feature_dir / "sta", feature_dir)
        if archive is not None:
            _discard_legacy_traces(archive, archived=True)
        _discard_corner_files(feature_dir, _is_sta_structured_file)

    discard_step_analysis_and_checklist(step)
    if clear_corner_logs:
        _discard_sta_startup_files(step, step_root)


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
    # Stale native scratch files must not mask a failed run. In published
    # destinations, clear only known STA artifacts for the requested modes.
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
    published_targets: list[Path] = []
    try:
        if "report" in modes:
            report_root = Path(report_dir)
            for source_path in report_paths:
                copy_sta_artifact(source_path, report_root)
                published_targets.append(report_root / source_path.name)
                published_sources.append(source_path)
            for sdf_path in sdf_paths:
                target = report_root / f"{sdf_path.name}.gz"
                compress_file_atomic(sdf_path, target, verify=True)
                published_targets.append(target)
                published_sources.append(sdf_path)
        if "structured" in modes:
            feature_root = Path(feature_dir)
            for source_path in structured_paths:
                copy_sta_artifact(source_path, feature_root)
                published_targets.append(feature_root / source_path.name)
                published_sources.append(source_path)
    except Exception:
        # Publication is all-or-nothing: a partial set left behind by a
        # failed run must not remain visible as current artifacts, while the
        # native scratch sources remain intact for inspection.
        for target in published_targets:
            unlink_owned_file(target)
        if "report" in modes:
            discard_sta_outputs(report_dir)
        if "structured" in modes:
            discard_sta_outputs(feature_dir)
        raise
    for source_path in published_sources:
        source_path.unlink(missing_ok=True)
