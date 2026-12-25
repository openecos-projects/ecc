"""Keep nominal iPW, per-corner estimates, activity and EMIR qualification separate."""

from chipcompiler.analysis.quality.evidence.stages import feature, published, supported
from chipcompiler.analysis.quality.evidence.values import (
    MAX_ROWS,
    amount,
    flag,
    percent,
)
from chipcompiler.analysis.quality.reader import Workspace, label, mapping, quantity, records
from chipcompiler.data.artifacts.names import STA_POWER_SUMMARY_FILENAME, temperature_token
from chipcompiler.data.types import StepEnum
from chipcompiler.utility.json import finite_number


def _scenario(data: dict) -> str | None:
    name = label(data.get("corner"))
    if not name:
        return None
    temp = finite_number(data.get("temp"))
    rc = label(data.get("rc"))
    if temp is not None:
        name += "_" + temperature_token(temp)
    if rc:
        name += "/" + rc
    return label(name, limit=256)


def _power(ws: Workspace, data: dict) -> dict:
    summary = supported(ws, StepEnum.POWER_ANALYSIS, data.get("power_summary"))
    dynamic = amount(summary.get("dynamic_uw"))
    leakage = amount(summary.get("leakage_uw"))
    total = amount(data.get("total_uw"))
    # A reported total can have its own rounding. Only derive missing totals.
    if "total_uw" not in data and dynamic is not None and leakage is not None:
        total = amount(dynamic + leakage)
    return {"totalUw": total, "dynamicUw": dynamic, "leakageUw": leakage}


def _activity(data: dict) -> str:
    if "vcd_used" in data and data["vcd_used"] is None:
        return "default"
    path = data.get("vcd_used")
    return "vcd" if isinstance(path, str) and path.strip() else "unknown"


def _emir(ws: Workspace) -> dict:
    data = supported(ws, StepEnum.EMIR, feature(ws, StepEnum.EMIR).get("emir"))
    em = mapping(data.get("em_summary"))
    supply = mapping(data.get("supply_coverage"))
    reported = quantity(data.get("emir_em_violation_count"))
    summary = quantity(em.get("violations"))
    if reported is not None and summary is not None and reported != summary:
        ws.issue("emir_count_conflict", "feature", StepEnum.EMIR)
    return {
        "synthetic": flag(data.get("technology_is_synthetic")),
        "exploratory": flag(data.get("exploratory")),
        "emViolations": reported,
        "vddWorstDropRatio": amount(data.get("emir_vdd_worst_drop_ratio")),
        "vssWorstBounceRatio": amount(data.get("emir_vss_worst_bounce_ratio")),
        "irDropRatio": amount(data.get("emir_ir_drop_ratio")),
        "emCoveragePercent": percent(em.get("coverage_percent")),
        "supplyCoveragePercent": percent(supply.get("coverage_percent")),
    }


def power(ws: Workspace) -> dict:
    step = StepEnum.POWER_ANALYSIS
    data = feature(ws, step)
    if not data and (directory := published(ws, step)):
        # Older step summaries provide no activity or scenario identity.
        summary = ws.read_json(directory / "feature" / STA_POWER_SUMMARY_FILENAME)
        data = {"power_summary": mapping(summary)}

    rows = records(data.get("corners"))
    corners = [
        {"name": name, **_power(ws, row)} for row in rows[:MAX_ROWS] if (name := _scenario(row))
    ]
    entries = records(data.get("power_groups"))
    groups = [
        {
            "name": name,
            "totalUw": amount(row.get("total_uw")),
            "percent": percent(row.get("percent")),
        }
        for row in entries[:MAX_ROWS]
        if (name := label(row.get("group")))
    ]
    if len(corners) < len(rows) or len(groups) < len(entries):
        ws.issue("power_coverage_partial", "feature", step)
    return {
        "corner": _scenario(data),
        "activity": _activity(data),
        **_power(ws, data),
        "groups": groups,
        "corners": corners,
        "emir": _emir(ws),
    }
