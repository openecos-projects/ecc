"""Publish validated datasets and invalidate stale power artifacts on reruns."""

import shutil
from pathlib import Path

from chipcompiler.analysis.qor.power import parse_power_summary, power_details
from chipcompiler.data.artifacts.power import power_report_path, power_step_path, power_summary_path
from chipcompiler.data.types import StepEnum
from chipcompiler.utility import json_write
from chipcompiler.utility.compressed_io import (
    compress_file_atomic,
    link_or_copy_atomic,
    move_file_atomic,
)

POWER_DATASET_COLUMNS = (
    "window_index",
    "begin_time_ns",
    "end_time_ns",
    "instance_name",
    "power_pin",
    "ground_pin",
    "voltage_v",
    "internal_power_w",
    "switching_power_w",
    "leakage_power_w",
)
POWER_DATASET_MODES = frozenset({"average", "windowed"})
_POWER_MAP_COMPONENTS = ("internal", "switching", "leakage", "total")


def publish_power_map_displays(data_dir: str | Path, feature_dir: str | Path) -> None:
    """Expose nominal heatmaps to viewers that switch steps using a feature map root."""
    reporter = power_report_path(data_dir).parent
    maps = Path(feature_dir) / "power_map"
    for component in _POWER_MAP_COMPONENTS:
        source = reporter / f"{component}-power.gdisplay"
        if not source.is_symlink() and source.is_file():
            link_or_copy_atomic(source, maps / f"{component}_power_w.gdisplay")


def publish_power_dataset(source: Path, output_dir: Path, *, compress: bool = True) -> Path:
    mode: str | None = None
    header: list[str] | None = None
    has_row = False
    with source.open(encoding="utf-8") as stream:
        for raw_line in stream:
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                if line.startswith("# mode="):
                    if mode is not None or header is not None:
                        raise ValueError(f"Duplicate power mode in dataset: {source}")
                    candidate = line.removeprefix("# mode=").strip()
                    if candidate not in POWER_DATASET_MODES:
                        raise ValueError(f"Invalid power mode '{candidate}' in dataset: {source}")
                    mode = candidate
                continue
            if header is None:
                header = line.split("\t")
                continue
            has_row = True
            break
    if mode is None or tuple(header or ()) != POWER_DATASET_COLUMNS or not has_row:
        raise ValueError(f"Empty or invalid power dataset: {source}")
    target = output_dir / ("power.tsv.gz" if compress else "power.tsv")
    if compress:
        compress_file_atomic(source, target, remove_source=True)
    else:
        move_file_atomic(source, target)
    return target


def _discard_subdirectories(root: str | Path | None) -> None:
    if root and Path(root).is_dir():
        for child in Path(root).iterdir():
            if child.is_dir():
                shutil.rmtree(child)


def discard_power_artifacts(
    data_dir: str | Path,
    feature_dir: str | Path,
    report_path: str | Path | None = None,
    geometry_dir: str | Path | None = None,
    *,
    corners_data_dir: str | Path | None = None,
    report_dir: str | Path | None = None,
) -> None:
    """Invalidate raw and derived power artifacts before an iPW rerun.

    The power step owns every subdirectory of its report and feature roots (the
    per-corner trees), so stale corners from a previous signoff set are removed too.
    """
    reporter_dir = power_report_path(data_dir).parent
    power_report_path(data_dir).unlink(missing_ok=True)
    (reporter_dir / "power_peaks.tsv").unlink(missing_ok=True)
    # A rerun without native geometry must not republish the previous heatmaps.
    for component in _POWER_MAP_COMPONENTS:
        (reporter_dir / f"{component}-power.gdisplay").unlink(missing_ok=True)
    if reporter_dir.is_dir():
        for pattern in ("power.tsv", "power_*.tsv"):
            for path in reporter_dir.glob(pattern):
                path.unlink(missing_ok=True)
        for staging in reporter_dir.glob(".power*.tmp"):
            if staging.is_dir():
                shutil.rmtree(staging)
            else:
                staging.unlink(missing_ok=True)
    for name in ("power.tsv", "power.tsv.gz"):
        (Path(feature_dir).parent / "output" / name).unlink(missing_ok=True)
    if corners_data_dir:
        corners_root = Path(corners_data_dir)
        if corners_root.exists():
            shutil.rmtree(corners_root)
    spatial = [Path(data_dir) / "power_geometry"]
    if geometry_dir:
        spatial.append(Path(geometry_dir) / "power")  # Pre-staging publications.
    for directory in spatial:
        for target in (directory, directory.with_suffix(".tmp")):
            if target.exists():
                shutil.rmtree(target)
    power_summary_path(feature_dir).unlink(missing_ok=True)
    power_step_path(feature_dir).unlink(missing_ok=True)
    if report_path:
        Path(report_path).unlink(missing_ok=True)
    _discard_subdirectories(report_dir)
    _discard_subdirectories(feature_dir)


def publish_power_report(data_dir: str | Path, report_path: str | Path) -> Path:
    """Atomically move iPW's native report to the step report path."""
    source_path = power_report_path(data_dir)
    if not source_path.is_file():
        raise FileNotFoundError(f"iPW power report does not exist: {source_path}")

    target_path = Path(report_path)
    move_file_atomic(source_path, target_path)
    return target_path


def write_power_summary(feature_dir: str | Path, payload: dict) -> Path:
    """Atomically write ECC's JSON power summary file."""
    summary_path = power_summary_path(feature_dir)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(summary_path, payload):
        raise OSError(f"Failed to write iPW power summary: {summary_path}")
    return summary_path


def write_power_step_artifact(feature_dir: str | Path, payload: dict) -> Path:
    """Atomically write the merged power_analysis step artifact."""
    step_path = power_step_path(feature_dir)
    step_path.parent.mkdir(parents=True, exist_ok=True)
    if not json_write(step_path, payload):
        raise OSError(f"Failed to write merged power step artifact: {step_path}")
    return step_path


def publish_power_summary(
    data_dir: str | Path, feature_dir: str | Path, *, report_path: Path | None = None
) -> Path:
    """Parse iPW's report and atomically publish ECC's JSON power summary."""
    summary, payload = parse_power_summary(data_dir, report_path=report_path)
    summary_path = write_power_summary(feature_dir, payload)
    write_power_step_artifact(
        feature_dir,
        {
            "schema_version": 1,
            "step": StepEnum.POWER_ANALYSIS.value,
            "power_summary": payload,
            **power_details(summary),
        },
    )
    return summary_path
