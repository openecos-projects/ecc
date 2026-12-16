"""iPW power-report publication and workspace lookup helpers."""

import re
import shutil
from math import isfinite
from pathlib import Path
from typing import TypedDict

from chipcompiler.data import StepEnum
from chipcompiler.tools.ecc.sta_qor import (
    POWER_UNIT_TO_UW,
    STA_POWER_REPORT_FILENAME,
    STA_POWER_SUMMARY_FILENAME,
    StaPowerSummary,
    read_sta_power_summary,
    sta_power_summary_payload,
    temperature_token,
)
from chipcompiler.utility import json_write
from chipcompiler.utility.compressed_io import compress_file_atomic, move_file_atomic

from .artifact_resolvers import resolve_instance_power


def power_report_path(data_dir: str | Path) -> Path:
    """Return iPW's native power report below its configured data directory."""
    return Path(data_dir) / "power_reporter" / STA_POWER_REPORT_FILENAME


def power_summary_path(feature_dir: str | Path) -> Path:
    """Return ECC's machine-readable summary location for a power step."""
    return Path(feature_dir) / STA_POWER_SUMMARY_FILENAME


def power_step_path(feature_dir: str | Path) -> Path:
    """Return the merged machine-readable power step artifact."""
    return Path(feature_dir) / f"{StepEnum.POWER_ANALYSIS.value}.step.json"


def native_power_report_path(power_step_directory: str | Path) -> Path:
    """Return the native iPW report of a power_analysis step."""
    return power_report_path(Path(power_step_directory) / "data" / "pw")


def published_power_report_path(power_step_directory: str | Path) -> Path:
    """Return the report a power_analysis step publishes."""
    return Path(power_step_directory) / "report" / f"{StepEnum.POWER_ANALYSIS.value}.rpt"


def power_report_source_path(power_step_directory: str | Path) -> Path:
    """Return the published report, or the native report before publication."""
    published = published_power_report_path(power_step_directory)
    return published if published.is_file() else native_power_report_path(power_step_directory)


def step_power_summary_path(power_step_directory: str | Path) -> Path:
    """Return the ECC power summary of a power_analysis step."""
    return power_summary_path(Path(power_step_directory) / "feature")


def instance_power_path(power_step_directory: str | Path) -> Path:
    """Return iPW's per-instance power TSV consumed by iEMIR."""
    return resolve_instance_power(Path(power_step_directory))


def publish_instance_power(data_dir: Path, output_dir: Path, *, compress: bool) -> Path:
    source = power_report_path(data_dir).with_name("instance_power.tsv")
    with source.open(encoding="utf-8") as stream:
        lines = (line.strip() for line in stream if line.strip() and not line.startswith("#"))
        header = next(lines, "").split("\t")
        if not {"instance_name", "total_power_w"} <= set(header) or not next(lines, ""):
            raise ValueError(f"Empty or invalid instance power report: {source}")
    target = output_dir / ("instance_power.tsv.gz" if compress else "instance_power.tsv")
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
    power_report_path(data_dir).unlink(missing_ok=True)
    power_report_path(data_dir).with_name("instance_power.tsv").unlink(missing_ok=True)
    for name in ("instance_power.tsv", "instance_power.tsv.gz"):
        (Path(feature_dir).parent / "output" / name).unlink(missing_ok=True)
    if corners_data_dir:
        corners_root = Path(corners_data_dir)
        if corners_root.exists():
            shutil.rmtree(corners_root)
    if geometry_dir:
        for name in ("power", "power.tmp"):
            target = Path(geometry_dir) / name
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


class PowerGroup(TypedDict):
    group: str
    internal_uw: float
    switching_uw: float
    leakage_uw: float
    total_uw: float
    percent: float
    attrs: str


def _scaled(text: str, scale: float = 1.0) -> float:
    value = float(text) * scale
    if not isfinite(value):
        raise ValueError("non-finite power report value")
    return value


def power_details(summary: StaPowerSummary) -> dict[str, float | None | list[PowerGroup]]:
    """Read the per-column units independently of the auto-scaled summary lines."""
    voltage = dynamic = leakage = None
    total = summary.dynamic_uw + summary.leakage_uw
    groups: list[PowerGroup] = []
    for line in summary.path.read_text(encoding="utf-8").splitlines():
        label, _, value = line.partition("=")
        try:
            match label.strip():
                case "Global Operating Voltage":
                    voltage = _scaled(value)
                case "Dynamic Power Units":
                    dynamic = POWER_UNIT_TO_UW.get(value.strip().removeprefix("1"))
                case "Leakage Power Units":
                    leakage = POWER_UNIT_TO_UW.get(value.strip().removeprefix("1"))

            fields = line.split()
            if len(fields) == 9 and fields[0] == "Total":
                total = _scaled(fields[-2], POWER_UNIT_TO_UW[fields[-1]])
            if dynamic is None or leakage is None:
                continue
            row = re.fullmatch(r"(.+?)\(\s*([\d.eE+-]+)\s*%\s*\)\s*(.*)", line)
            if row is None:
                continue
            columns, percent, attrs = row.groups()
            group, internal, switching, leak, combined = columns.split()
            # The combined column uses dynamic units, including leakage.
            groups.append(
                PowerGroup(
                    group=group,
                    internal_uw=_scaled(internal, dynamic),
                    switching_uw=_scaled(switching, dynamic),
                    leakage_uw=_scaled(leak, leakage),
                    total_uw=_scaled(combined, dynamic),
                    percent=_scaled(percent),
                    attrs=attrs.strip(),
                )
            )
        except (KeyError, ValueError):
            continue
    return {"operating_voltage_v": voltage, "total_uw": total, "power_groups": groups}


def parse_power_summary(
    data_dir: str | Path, *, report_path: Path | None = None
) -> tuple[StaPowerSummary, dict]:
    """Parse iPW's native power report into its structured summary and JSON payload."""
    source_path = report_path or power_report_path(data_dir)
    if not source_path.is_file():
        raise FileNotFoundError(f"iPW power report does not exist: {source_path}")

    summary = read_sta_power_summary(source_path)
    if summary is None:
        raise ValueError(f"iPW power report is not parseable: {source_path}")
    return summary, sta_power_summary_payload(summary)


def parse_power_summary_payload(data_dir: str | Path, *, report_path: Path | None = None) -> dict:
    """Parse iPW's native power report into ECC's JSON summary payload."""
    _summary, payload = parse_power_summary(data_dir, report_path=report_path)
    return payload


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


def aggregate_worst_case_power(corner_entries: list[dict]) -> dict:
    """Compute worst-case power totals (in mW) across all analyzed corners."""
    if not corner_entries:
        return {}

    def _corner_label(entry: dict) -> str:
        temp = entry.get("temp")
        if temp is not None:
            return f"{entry['corner']}_{temperature_token(temp)}/{entry['rc']}"
        return f"{entry['corner']}/{entry['rc']}"

    def _total_uw(entry: dict) -> float:
        summary = entry["power_summary"]
        return float(summary["dynamic_uw"]) + float(summary["leakage_uw"])

    max_total_entry = max(corner_entries, key=_total_uw)
    max_leakage_entry = max(
        corner_entries,
        key=lambda entry: float(entry["power_summary"]["leakage_uw"]),
    )
    max_internal_uw = max(float(entry["power_summary"]["internal_uw"]) for entry in corner_entries)
    max_switching_uw = max(
        float(entry["power_summary"]["switching_uw"]) for entry in corner_entries
    )
    return {
        "max_total_power_mw": _total_uw(max_total_entry) / 1000.0,
        "max_total_corner": _corner_label(max_total_entry),
        "max_leakage_power_mw": float(max_leakage_entry["power_summary"]["leakage_uw"]) / 1000.0,
        "max_leakage_corner": _corner_label(max_leakage_entry),
        "max_internal_power_mw": max_internal_uw / 1000.0,
        "max_switching_power_mw": max_switching_uw / 1000.0,
    }
