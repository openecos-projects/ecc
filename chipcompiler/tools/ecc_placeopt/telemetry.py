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


def _number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _stage(row: dict) -> PlaceOptStageTelemetry:
    def ns(key: str) -> float | None:
        ps = _number(row.get(key + "_ps"))
        return ps * 1e-3 if ps is not None else _number(row.get(key + "_ns"))

    violations = row.get("legal_violations")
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
    )


def parse_telemetry_file(path: Path) -> PlaceOptTelemetry:
    data = json_read_strict(path)
    if not isinstance(data, dict) or not isinstance(data.get("stages", []), list):
        raise ValueError("Invalid PlaceOpt telemetry document")
    rows = data.get("stages", [])
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid PlaceOpt telemetry stage")
    stages = tuple(_stage(row) for row in rows)
    last = _stage((rows[-1] if rows else {}) | data)
    provenance = data.get("rc_provenance", {})
    if not isinstance(provenance, dict):
        raise ValueError("Invalid PlaceOpt RC provenance")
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
    )


def _unauthorized_rc_fallback(rc: dict) -> bool:
    if (
        rc.get("unauthorized_fallback")
        or rc.get("fallback_authorized") is False
        and rc.get("fallback_used")
    ):
        return True
    if (rc.get("fallback") or rc.get("fallback_used") or rc.get("rc_fallback")) and not (
        rc.get("fallback_authorized") is True or rc.get("allow_rc_fallback") is True
    ):
        return True
    return any(_unauthorized_rc_fallback(v) for v in rc.values() if isinstance(v, dict))


def validate_step_completion_gate(
    step_name: str, telemetry: PlaceOptTelemetry, *, no_clock: bool = False
) -> list[str]:
    failures: list[str] = []
    if telemetry.cancelled:
        failures.append("PlaceOpt invocation was cancelled")
    if telemetry.ok is False:
        failures.append(telemetry.failure_reason or "PlaceOpt telemetry ok is false")
    elif not telemetry.completed or telemetry.failure_reason:
        failures.append(telemetry.failure_reason or "PlaceOpt telemetry completed is not true")
    if _unauthorized_rc_fallback(telemetry.rc_provenance):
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
