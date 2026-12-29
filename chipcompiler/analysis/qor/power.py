"""Structured and native iPW summary readers."""

import re
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import TypedDict

from chipcompiler.data.artifacts.names import temperature_token
from chipcompiler.data.artifacts.power import power_report_path
from chipcompiler.data.types import StepEnum
from chipcompiler.utility import json_read
from chipcompiler.utility.json import finite_number


@dataclass(frozen=True)
class StaPowerSummary:
    path: Path
    internal_uw: float
    switching_uw: float
    dynamic_uw: float
    leakage_uw: float


# iSTA picks the unit by magnitude for each summary line (pW/nW/uW/mW/W).
POWER_UNIT_TO_UW = {
    "pW": 1e-6,
    "nW": 1e-3,
    "uW": 1.0,
    "mW": 1e3,
    "W": 1e6,
}

_POWER_SUMMARY_PATTERN = re.compile(
    r"^(Cell Internal Power|Net Switching Power|Total Dynamic Power|Cell Leakage Power)"
    r"\s*=\s*(\S+)\s+(pW|nW|uW|mW|W)\s*$"
)


def _power_value_uw(number_text: str, unit: str) -> float | None:
    try:
        value = float(number_text)
    except ValueError:
        return None
    if not isfinite(value) or value < 0:
        return None
    return value * POWER_UNIT_TO_UW[unit]


def read_sta_power_summary(path: Path) -> StaPowerSummary | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None

    values = {}
    for line in lines:
        match = _POWER_SUMMARY_PATTERN.match(line.strip())
        if match is None:
            continue
        label, number_text, unit = match.groups()
        value_uw = _power_value_uw(number_text, unit)
        if value_uw is None or label in values:
            return None
        values[label] = value_uw

    try:
        return StaPowerSummary(
            path=path,
            internal_uw=values["Cell Internal Power"],
            switching_uw=values["Net Switching Power"],
            dynamic_uw=values["Total Dynamic Power"],
            leakage_uw=values["Cell Leakage Power"],
        )
    except KeyError:
        return None


_STA_POWER_SUMMARY_FIELDS = ("internal_uw", "switching_uw", "dynamic_uw", "leakage_uw")


def sta_power_summary_payload(summary: StaPowerSummary) -> dict:
    return {
        "schema_version": 1,
        "internal_uw": summary.internal_uw,
        "switching_uw": summary.switching_uw,
        "dynamic_uw": summary.dynamic_uw,
        "leakage_uw": summary.leakage_uw,
    }


def _power_summary_from_payload(data: dict, path: Path) -> StaPowerSummary | None:
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None

    values = {}
    for field in _STA_POWER_SUMMARY_FIELDS:
        value = finite_number(data.get(field))
        if value is None or value < 0:
            return None
        values[field] = value

    return StaPowerSummary(path=path, **values)


def read_sta_power_summary_json(path: Path) -> StaPowerSummary | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    return _power_summary_from_payload(json_read(path), path)


def read_power_step_summary_json(path: Path) -> StaPowerSummary | None:
    """Read the canonical merged power_analysis step artifact."""
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    data = json_read(path)
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("step") != StepEnum.POWER_ANALYSIS.value
    ):
        return None

    power_summary = data.get("power_summary")
    if not isinstance(power_summary, dict):
        return None
    return _power_summary_from_payload(power_summary, path)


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
