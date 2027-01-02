"""Read native stage evidence without treating pre-DR timing as signoff timing."""

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.types import StepEnum
from chipcompiler.utility.json import json_read_strict


@dataclass(frozen=True)
class PlaceOptStageTelemetry:
    stage: str
    metrics_stage: str = ""
    setup_wns_ns: float | None = None
    setup_tns_ns: float | None = None
    hold_wns_ns: float | None = None
    hold_tns_ns: float | None = None
    legal: bool | None = None
    legal_violations: int | None = None
    gr_overflow: float | None = None
    wall_ms: float | None = None
    executed_gp: bool | None = None
    invoked_icts: bool | None = None
    dr_drc_clean: bool | None = None
    dr_within_net_violations: int | None = None
    dr_among_net_violations: int | None = None
    dr_total_violations: int | None = None
    dr_via_count: int | None = None
    dr_patch_count: int | None = None
    dr_wirelength_um: float | None = None


@dataclass(frozen=True)
class PlaceOptTelemetry:
    completed: bool = False
    stopped_after: str = ""
    terminal_stage: str = ""
    stages: tuple[PlaceOptStageTelemetry, ...] = ()
    executed_gp: bool | None = None
    invoked_icts: bool | None = None
    legal: bool | None = None
    legal_violations: int | None = None
    gr_overflow: float | None = None
    metrics_stage: str = ""
    rc_provenance: dict[str, Any] = field(default_factory=dict)
    hold_margin_effective_ns: float | None = None
    failure_reason: str = ""
    clamping_reasons: tuple[str, ...] = ()
    design_name: str = ""
    ok: bool | None = None
    cancelled: bool = False
    total_wall_ms: float | None = None
    sta_backend: str = ""
    min_corner_active: bool | None = None
    clock_tree_exported: bool | None = None
    clock_tree_out_dir: str = ""
    dr_drc_clean: bool | None = None
    dr_within_net_violations: int | None = None
    dr_among_net_violations: int | None = None
    dr_total_violations: int | None = None
    dr_via_count: int | None = None
    dr_patch_count: int | None = None
    dr_wirelength_um: float | None = None


def _number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _nonneg_number(value: object) -> float | None:
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _stage(row: dict) -> PlaceOptStageTelemetry:
    def ns(key: str) -> float | None:
        ps = _number(row.get(key + "_ps"))
        return ps * 1e-3 if ps is not None else _number(row.get(key + "_ns"))

    violations = row.get("legal_violations")
    dr_drc_clean = row.get("dr_drc_clean")
    return PlaceOptStageTelemetry(
        stage=row.get("stage", ""),
        metrics_stage=row.get("metrics_stage") or ("pre_dr" if row.get("dr_mode") else ""),
        setup_wns_ns=ns("setup_wns"),
        setup_tns_ns=ns("setup_tns"),
        hold_wns_ns=ns("hold_wns"),
        hold_tns_ns=ns("hold_tns"),
        legal=row.get("legal"),
        legal_violations=violations if type(violations) is int else None,
        gr_overflow=_number(row.get("gr_overflow")),
        wall_ms=_number(row.get("wall_ms")),
        executed_gp=row.get("executed_gp"),
        invoked_icts=row.get("invoked_icts"),
        dr_drc_clean=dr_drc_clean if isinstance(dr_drc_clean, bool) else None,
        dr_within_net_violations=_nonneg_int(row.get("dr_within_net_violations")),
        dr_among_net_violations=_nonneg_int(row.get("dr_among_net_violations")),
        dr_total_violations=_nonneg_int(row.get("dr_total_violations")),
        dr_via_count=_nonneg_int(row.get("dr_via_count")),
        dr_patch_count=_nonneg_int(row.get("dr_patch_count")),
        dr_wirelength_um=_nonneg_number(row.get("dr_wirelength_um")),
    )


def _parse_rc_provenance(raw: object) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        raise ValueError("Invalid PlaceOpt RC provenance")
    text = raw.strip()
    if not text:
        return {}
    if text == "not_initialized":
        return {"raw": text}
    if text in {"tech_lef_fallback", "captbl_load_failed"} or "fallback" in text:
        return {"raw": text, "fallback": True}

    def _late_mode(token: str) -> str:
        if token == "captbl_3d":
            return "captbl"
        if token in {"tech_lef_or_default", "sizer_layer_rc"}:
            return "lef_rc"
        return token

    def _early_mode(token: str) -> str:
        if token == "captbl_3d_early_res":
            return "early_res_captbl"
        if token == "captbl_3d":
            return "early_captbl"
        if token in {"tech_lef_or_default", "sizer_layer_rc"}:
            return "lef_rc"
        return token

    late_part, sep, early_part = text.partition("+early_")
    late_mode = _late_mode(late_part)
    provenance: dict[str, Any] = {"raw": text, "late": {"mode": late_mode}}
    if sep:
        provenance["early"] = {"mode": _early_mode(early_part)}
    elif late_mode == "lef_rc":
        provenance["early"] = {"mode": "lef_rc"}
    return provenance


def parse_telemetry_file(path: Path) -> PlaceOptTelemetry:
    data = json_read_strict(path)
    if not isinstance(data, dict) or not isinstance(data.get("stages", []), list):
        raise ValueError("Invalid PlaceOpt telemetry document")
    rows = data.get("stages", [])
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid PlaceOpt telemetry stage")
    stages = tuple(_stage(row) for row in rows)
    merged_last = dict(rows[-1]) if rows else {}
    merged_last.update({k: v for k, v in data.items() if v is not None})
    last = _stage(merged_last)
    provenance = _parse_rc_provenance(data.get("rc_provenance", {}))
    if data.get("rc_fallback"):
        provenance["fallback"] = True
    if data.get("unauthorized_rc_fallback"):
        provenance["unauthorized_fallback"] = True
    standalone = data.get("standalone_gp_executed")
    if standalone is None and data.get("mode") == "placement":
        standalone = data.get("executed")
    return PlaceOptTelemetry(
        completed=data.get("completed") is True,
        failure_reason=data.get("failure_reason", ""),
        stopped_after=data.get("stopped_after", ""),
        terminal_stage=data.get("terminal_stage") or last.stage,
        stages=stages,
        executed_gp=data.get(
            "executed_gp",
            next((s.executed_gp for s in stages if s.executed_gp is not None), standalone),
        ),
        invoked_icts=data.get(
            "invoked_icts",
            next((s.invoked_icts for s in stages if s.invoked_icts is not None), None),
        ),
        legal=last.legal,
        legal_violations=last.legal_violations,
        gr_overflow=last.gr_overflow,
        metrics_stage=last.metrics_stage,
        rc_provenance=provenance,
        hold_margin_effective_ns=_number(data.get("hold_margin_effective_ns")),
        clamping_reasons=tuple(data.get("clamping_reasons", [])),
        design_name=str(data.get("design_name") or ""),
        ok=data.get("ok") if isinstance(data.get("ok"), bool) else None,
        cancelled=data.get("cancelled") is True,
        total_wall_ms=_number(data.get("total_wall_ms")),
        sta_backend=str(data.get("sta_backend") or ""),
        min_corner_active=(
            data.get("min_corner_active")
            if isinstance(data.get("min_corner_active"), bool)
            else None
        ),
        clock_tree_exported=(
            data.get("clock_tree_exported")
            if isinstance(data.get("clock_tree_exported"), bool)
            else None
        ),
        clock_tree_out_dir=str(data.get("clock_tree_out_dir") or ""),
        dr_drc_clean=last.dr_drc_clean,
        dr_within_net_violations=last.dr_within_net_violations,
        dr_among_net_violations=last.dr_among_net_violations,
        dr_total_violations=last.dr_total_violations,
        dr_via_count=last.dr_via_count,
        dr_patch_count=last.dr_patch_count,
        dr_wirelength_um=last.dr_wirelength_um,
    )


def _unauthorized_rc_fallback(rc: dict, *, allow_rc_fallback: bool = False) -> bool:
    if (
        rc.get("unauthorized_fallback")
        or rc.get("fallback_authorized") is False
        and rc.get("fallback_used")
    ):
        return True
    if (rc.get("fallback") or rc.get("fallback_used") or rc.get("rc_fallback")) and not (
        allow_rc_fallback
        or rc.get("fallback_authorized") is True
        or rc.get("allow_rc_fallback") is True
    ):
        return True
    return any(
        _unauthorized_rc_fallback(v, allow_rc_fallback=allow_rc_fallback)
        for v in rc.values()
        if isinstance(v, dict)
    )


def validate_step_completion_gate(
    step_name: str,
    telemetry: PlaceOptTelemetry,
    *,
    no_clock: bool = False,
    allow_rc_fallback: bool = False,
) -> list[str]:
    failures: list[str] = []
    if telemetry.cancelled:
        failures.append("PlaceOpt invocation was cancelled")
    if telemetry.ok is False:
        failures.append(telemetry.failure_reason or "PlaceOpt telemetry ok is false")
    elif telemetry.failure_reason:
        failures.append(telemetry.failure_reason)
    elif not telemetry.completed and not (telemetry.ok is True and telemetry.stopped_after):
        failures.append("PlaceOpt telemetry completed is not true")
    if _unauthorized_rc_fallback(telemetry.rc_provenance, allow_rc_fallback=allow_rc_fallback):
        failures.append("Unauthorized RC fallback")
    ends = {telemetry.terminal_stage, telemetry.stopped_after}
    if step_name in (StepEnum.PLACEMENT, StepEnum.CTS):
        if telemetry.legal is not True:
            failures.append("Placement is not legal")
        if telemetry.legal_violations != 0:
            failures.append("Expected legal_violations == 0")
    if step_name == StepEnum.PLACEMENT:
        if telemetry.executed_gp is not True:
            failures.append("Missing executed_gp confirmation")
        if not no_clock and not ends.intersection({"legalize", "place_opt", "dp"}):
            failures.append("Expected placement to stop after legalize")
    elif step_name == StepEnum.CTS:
        if telemetry.invoked_icts is not True:
            failures.append("Missing invoked_icts confirmation")
        if "post_cts" not in ends:
            failures.append("Expected post_cts completion")
    elif step_name == StepEnum.ROUTING:
        if telemetry.stages:
            ends.add(telemetry.stages[-1].stage)
        if telemetry.terminal_stage != "detailed_route" or ends.intersection(
            {"detailed_route_handoff", "post_dr_spef_eco"}
        ):
            failures.append(f"Expected detailed_route completion, got {telemetry.terminal_stage!r}")
    elif step_name != StepEnum.MACRO_PLACEMENT:
        failures.append(f"Unsupported PlaceOpt step {step_name!r}")
    return failures
