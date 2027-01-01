import re
from pathlib import Path

from chipcompiler.data.artifacts.names import temperature_token
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.sta_liberty import select_liberty_group
from chipcompiler.tools.ecc.measurements.roles import _relative_step_path
from chipcompiler.tools.ecc.qor_gates import (
    STA_DRV_METRIC_IDS,
)
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)
from chipcompiler.utility import json_read

STA_TIMING_NEAR_FAIL_SLACK_NS = 0.05
_PROCESS_CORNER_PATTERN = re.compile(r"(?:^|[_./-])(tt|ss|ff|sf|fs)(?=[_./-]|$)", re.IGNORECASE)
_VOLTAGE_PATTERN = re.compile(r"(?:^|[_./-])(\d+p\d+)(?=[_./-]|$)", re.IGNORECASE)


def _liberty_process_corner(paths) -> str:
    corners = {
        match.group(1).upper()
        for path in paths
        if isinstance(path, str)
        for match in [_PROCESS_CORNER_PATTERN.search(path)]
        if match is not None
    }
    if len(corners) == 1:
        return next(iter(corners))
    return "mixed" if corners else "unknown"


def _liberty_voltage(paths) -> float | None:
    voltages = {
        float(match.group(1).lower().replace("p", "."))
        for path in paths
        if isinstance(path, str)
        for match in [_VOLTAGE_PATTERN.search(path)]
        if match is not None
    }
    return next(iter(voltages)) if len(voltages) == 1 else None


def _format_signoff_corner_label(
    configured_role: str,
    process_corner: str,
    voltage_v: float | None,
    temperature_c,
    rc_corner: str,
) -> str:
    voltage = f"{voltage_v:g} V" if voltage_v is not None else "voltage unknown"
    temperature = _qor_number(temperature_c)
    temperature_text = f"{temperature:g} C" if temperature is not None else "temperature unknown"
    return " - ".join(
        (
            configured_role,
            process_corner,
            voltage,
            temperature_text,
            rc_corner,
        )
    )


def _sta_group_status(coverage_status: str, first_value, second_value, violation_count) -> str:
    if first_value is None or second_value is None or violation_count is None:
        return "unavailable" if coverage_status == "unavailable" else "incomplete"
    if first_value < 0 or second_value < 0 or violation_count > 0:
        return "blocked"
    return "pass" if coverage_status == "pass" else "incomplete"


def _sta_frequency_status(coverage_status: str, frequency) -> str:
    if frequency is None:
        return "incomplete" if coverage_status == "incomplete" else "unavailable"
    return "pass" if coverage_status == "pass" else "incomplete"


def _sta_signoff_metrics(
    workspace: Workspace,
    step: WorkspaceStep,
    qor_paths: list[tuple[str, Path]],
    summaries,
    setup_wns,
    setup_corner: str,
    setup_tns,
    setup_tns_corner: str,
    setup_violation_count,
    hold_wns,
    hold_corner: str,
    hold_tns,
    hold_tns_corner: str,
    hold_violation_count,
    frequency,
    frequency_corner: str,
    drv_counts: dict | None = None,
    reg2reg_frequency=None,
    reg2reg_frequency_corner: str = "",
) -> dict:
    sta_data = json_read(workspace.config.get(StepEnum.STA.value, ""))
    sta_data = sta_data if isinstance(sta_data, dict) else {}
    expected_paths_by_corner = dict(qor_paths)
    summaries_by_corner = {summary.corner: summary for summary in summaries}
    corners = []
    for signoff_group in sta_data.get("signoff", []):
        if not isinstance(signoff_group, dict):
            continue
        for configured_role, rc_corners in signoff_group.items():
            if isinstance(rc_corners, str):
                rc_corners = [rc_corners]
            if not isinstance(rc_corners, list):
                continue
            for rc_corner in rc_corners:
                if not isinstance(rc_corner, str) or not rc_corner:
                    continue
                liberty = select_liberty_group(
                    sta_data.get("liberty", []), configured_role, rc_corner
                )
                if liberty is None:
                    continue
                temperature_c = _qor_number(liberty.get("temperature"))
                liberty_paths = liberty.get("path", [])
                if isinstance(liberty_paths, str):
                    liberty_paths = [liberty_paths]
                liberty_paths = liberty_paths if isinstance(liberty_paths, list) else []
                process_corner = _liberty_process_corner(liberty_paths)
                voltage_v = _liberty_voltage(liberty_paths)
                sta_corner = (
                    f"{configured_role}_{temperature_token(liberty.get('temperature'))}/{rc_corner}"
                )
                expected_path = expected_paths_by_corner.get(sta_corner)
                summary = summaries_by_corner.get(sta_corner)
                if summary is not None:
                    availability = "available"
                    reason = None
                elif expected_path is not None and expected_path.is_file():
                    availability = "unparseable"
                    reason = "invalid_qor_summary"
                else:
                    availability = "missing"
                    reason = "missing_qor_summary"
                corners.append(
                    {
                        "sta_corner": sta_corner,
                        "configured_role": configured_role,
                        "process_corner": process_corner,
                        "voltage_v": voltage_v,
                        "temperature_c": temperature_c,
                        "rc_corner": rc_corner,
                        "label": _format_signoff_corner_label(
                            configured_role,
                            process_corner,
                            voltage_v,
                            temperature_c,
                            rc_corner,
                        ),
                        "availability": availability,
                        "reason": reason,
                        "summary_file": _relative_step_path(step, expected_path),
                    }
                )

    available_corners = [corner for corner in corners if corner["availability"] == "available"]
    missing_corners = [
        corner["sta_corner"] for corner in corners if corner["availability"] == "missing"
    ]
    unparseable_corners = [
        corner["sta_corner"] for corner in corners if corner["availability"] == "unparseable"
    ]
    if not corners:
        coverage_status = "unavailable"
    elif missing_corners or unparseable_corners:
        coverage_status = "incomplete"
    else:
        coverage_status = "pass"

    setup_status = _sta_group_status(coverage_status, setup_wns, setup_tns, setup_violation_count)
    hold_status = _sta_group_status(coverage_status, hold_wns, hold_tns, hold_violation_count)
    frequency_status = _sta_frequency_status(coverage_status, frequency)
    reg2reg_frequency_status = _sta_frequency_status(coverage_status, reg2reg_frequency)
    drv_counts = drv_counts or {}
    drv_values = [drv_counts.get(metric_id) for metric_id in STA_DRV_METRIC_IDS]
    if any(value is None for value in drv_values):
        drv_status = "unavailable" if coverage_status == "unavailable" else "incomplete"
    elif any(value is not None and value > 0 for value in drv_values):
        drv_status = "blocked"
    else:
        drv_status = "pass" if coverage_status == "pass" else "incomplete"
    return {
        "schema_version": 1,
        "coverage": {
            "status": coverage_status,
            "expected_count": len(corners),
            "available_count": len(available_corners),
            "missing_count": len(missing_corners),
            "unparseable_count": len(unparseable_corners),
            "missing_corners": missing_corners,
            "unparseable_corners": unparseable_corners,
        },
        "corners": corners,
        "setup": {
            "status": setup_status,
            "worst_wns_ns": setup_wns,
            "worst_wns_corner": setup_corner or None,
            "worst_tns_ns": setup_tns,
            "worst_tns_corner": setup_tns_corner or None,
            "violation_count": setup_violation_count,
        },
        "hold": {
            "status": hold_status,
            "worst_wns_ns": hold_wns,
            "worst_wns_corner": hold_corner or None,
            "worst_tns_ns": hold_tns,
            "worst_tns_corner": hold_tns_corner or None,
            "violation_count": hold_violation_count,
        },
        "frequency": {
            "status": frequency_status,
            "minimum_mhz": frequency,
            "corner": frequency_corner or None,
        },
        "reg2reg_frequency": {
            "status": reg2reg_frequency_status,
            "minimum_mhz": reg2reg_frequency,
            "corner": reg2reg_frequency_corner or None,
        },
        "drv": {
            "status": drv_status,
            "max_transition_violation_count": drv_counts.get("sta_max_transition_violation_count"),
            "max_capacitance_violation_count": drv_counts.get(
                "sta_max_capacitance_violation_count"
            ),
            "max_fanout_violation_count": drv_counts.get("sta_max_fanout_violation_count"),
        },
    }
