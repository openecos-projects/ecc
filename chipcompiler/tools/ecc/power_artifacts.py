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


def discard_power_artifacts(
    data_dir: str | Path,
    feature_dir: str | Path,
    report_path: str | Path | None = None,
    geometry_dir: str | Path | None = None,
) -> None:
    """Invalidate raw and derived power artifacts before an iPW rerun."""
    power_report_path(data_dir).unlink(missing_ok=True)
    power_report_path(data_dir).with_name("instance_power.tsv").unlink(missing_ok=True)
    for name in ("instance_power.tsv", "instance_power.tsv.gz"):
        (Path(feature_dir).parent / "output" / name).unlink(missing_ok=True)
    if geometry_dir:
        for name in ("power", "power.tmp"):
            target = Path(geometry_dir) / name
            if target.exists():
                shutil.rmtree(target)
    power_summary_path(feature_dir).unlink(missing_ok=True)
    power_step_path(feature_dir).unlink(missing_ok=True)
    if report_path:
        Path(report_path).unlink(missing_ok=True)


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


def _power_details(summary: StaPowerSummary) -> dict[str, float | None | list[PowerGroup]]:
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


def publish_power_summary(
    data_dir: str | Path, feature_dir: str | Path, *, report_path: Path | None = None
) -> Path:
    """Parse iPW's report and atomically publish ECC's JSON power summary."""
    report_path = report_path or power_report_path(data_dir)
    if not report_path.is_file():
        raise FileNotFoundError(f"iPW power report does not exist: {report_path}")

    summary = read_sta_power_summary(report_path)
    if summary is None:
        raise ValueError(f"iPW power report is not parseable: {report_path}")

    summary_path = power_summary_path(feature_dir)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    payload = sta_power_summary_payload(summary)
    if not json_write(summary_path, payload):
        raise OSError(f"Failed to write iPW power summary: {summary_path}")
    step_path = power_step_path(feature_dir)
    step_payload = {
        "schema_version": 1,
        "step": StepEnum.POWER_ANALYSIS.value,
        "power_summary": payload,
        **_power_details(summary),
    }
    if not json_write(step_path, step_payload):
        raise OSError(f"Failed to write merged power step artifact: {step_path}")
    return summary_path
