"""Telemetry JSON parsing and StepMetrics construction for ecc-placeopt."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.step.metrics import StepMetrics, save_metrics
from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import json_read

from .builder import placeopt_telemetry_path

__all__ = [
    "PlaceOptStageTelemetry",
    "PlaceOptTelemetry",
    "build_step_metrics",
    "parse_telemetry_json",
]


@dataclass(frozen=True)
class PlaceOptStageTelemetry:
    """Single stage record from ``ecc-placeopt --telemetry-json``."""

    stage: str
    wall_ms: float = 0.0
    setup_wns_ps: float | None = None
    setup_tns_ps: float | None = None
    hold_wns_ps: float | None = None
    hold_tns_ps: float | None = None
    drv_slew: int | None = None
    drv_cap: int | None = None
    drv_fanout: int | None = None
    legal: bool | None = None
    legal_violations: int | None = None
    alive_insts: int | None = None
    area_um2: float | None = None
    wirelength_dbu: float | None = None
    gr_overflow: float | None = None
    dr_mode: str | None = None
    metrics_stage: str | None = None
    checkpoint_def: str | None = None
    checkpoint_verilog: str | None = None


@dataclass(frozen=True)
class PlaceOptTelemetry:
    """Parsed top-level ``ecc-placeopt --telemetry-json`` payload."""

    design_name: str = ""
    completed: bool = False
    stopped_after: str = ""
    failure_reason: str = ""
    total_wall_ms: float = 0.0
    stages: tuple[PlaceOptStageTelemetry, ...] = field(default_factory=tuple)

    @property
    def final_stage(self) -> PlaceOptStageTelemetry | None:
        return self.stages[-1] if self.stages else None

    @property
    def succeeded(self) -> bool:
        return bool(self.completed or self.stopped_after) and not self.failure_reason


def _opt_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _opt_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _opt_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return None


def parse_telemetry_json(path: str | Path) -> PlaceOptTelemetry | None:
    """Load and parse an ``ecc-placeopt --telemetry-json`` file, or ``None``."""
    resolved = Path(path)
    if not resolved.is_file():
        return None
    raw = json_read(resolved)
    if not isinstance(raw, dict):
        return None

    stages_raw = raw.get("stages", [])
    stages: list[PlaceOptStageTelemetry] = []
    if isinstance(stages_raw, list):
        for entry in stages_raw:
            if not isinstance(entry, dict):
                continue
            stages.append(
                PlaceOptStageTelemetry(
                    stage=str(entry.get("stage", "")),
                    wall_ms=_opt_float(entry.get("wall_ms")) or 0.0,
                    setup_wns_ps=_opt_float(entry.get("setup_wns_ps")),
                    setup_tns_ps=_opt_float(entry.get("setup_tns_ps")),
                    hold_wns_ps=_opt_float(entry.get("hold_wns_ps")),
                    hold_tns_ps=_opt_float(entry.get("hold_tns_ps")),
                    drv_slew=_opt_int(entry.get("drv_slew")),
                    drv_cap=_opt_int(entry.get("drv_cap")),
                    drv_fanout=_opt_int(entry.get("drv_fanout")),
                    legal=_opt_bool(entry.get("legal")),
                    legal_violations=_opt_int(entry.get("legal_violations")),
                    alive_insts=_opt_int(entry.get("alive_insts")),
                    area_um2=_opt_float(entry.get("area_um2")),
                    wirelength_dbu=_opt_float(entry.get("wirelength_dbu")),
                    gr_overflow=_opt_float(entry.get("gr_overflow")),
                    dr_mode=(str(entry["dr_mode"]) if entry.get("dr_mode") is not None else None),
                    metrics_stage=(
                        str(entry["metrics_stage"])
                        if entry.get("metrics_stage") is not None
                        else None
                    ),
                    checkpoint_def=(
                        str(entry["checkpoint_def"])
                        if entry.get("checkpoint_def") is not None
                        else None
                    ),
                    checkpoint_verilog=(
                        str(entry["checkpoint_verilog"])
                        if entry.get("checkpoint_verilog") is not None
                        else None
                    ),
                )
            )

    return PlaceOptTelemetry(
        design_name=str(raw.get("design_name", "")),
        completed=bool(raw.get("completed", False)),
        stopped_after=str(raw.get("stopped_after", "") or ""),
        failure_reason=str(raw.get("failure_reason", "") or ""),
        total_wall_ms=_opt_float(raw.get("total_wall_ms")) or 0.0,
        stages=tuple(stages),
    )


def telemetry_to_metrics_dict(
    step: EccStep,
    telemetry: PlaceOptTelemetry,
) -> dict[str, Any]:
    """Convert structured telemetry into the canonical ``StepMetrics.data`` payload."""
    final = telemetry.final_stage
    payload: dict[str, Any] = {
        "name": step.name,
        "tool": ToolName.PLACEOPT.value,
        "design_name": telemetry.design_name,
        "completed": telemetry.completed,
        "stopped_after": telemetry.stopped_after,
        "failure_reason": telemetry.failure_reason,
        "total_wall_ms": telemetry.total_wall_ms,
        "stage_count": len(telemetry.stages),
        "stages": [
            {
                "stage": s.stage,
                "wall_ms": s.wall_ms,
                "setup_wns_ps": s.setup_wns_ps,
                "setup_tns_ps": s.setup_tns_ps,
                "hold_wns_ps": s.hold_wns_ps,
                "hold_tns_ps": s.hold_tns_ps,
                "drv_slew": s.drv_slew,
                "drv_cap": s.drv_cap,
                "drv_fanout": s.drv_fanout,
                "legal": s.legal,
                "legal_violations": s.legal_violations,
                "alive_insts": s.alive_insts,
                "area_um2": s.area_um2,
                "wirelength_dbu": s.wirelength_dbu,
                "gr_overflow": s.gr_overflow,
                "dr_mode": s.dr_mode,
                "metrics_stage": s.metrics_stage,
                "checkpoint_def": s.checkpoint_def,
                "checkpoint_verilog": s.checkpoint_verilog,
            }
            for s in telemetry.stages
        ],
    }
    if final is not None:
        payload["final_stage"] = final.stage
        payload["final_metrics_stage"] = final.metrics_stage
        payload["checkpoint_def"] = final.checkpoint_def
        payload["checkpoint_verilog"] = final.checkpoint_verilog
        if final.metrics_stage == "pre_dr":
            # Never promote pre-DR timing as post-DR routed timing; keep explicit provenance.
            payload["setup_wns_ps"] = None
            payload["setup_tns_ps"] = None
            payload["hold_wns_ps"] = None
            payload["hold_tns_ps"] = None
            payload["drv_slew"] = None
            payload["drv_cap"] = None
            payload["drv_fanout"] = None
            payload["pre_dr_setup_wns_ps"] = final.setup_wns_ps
            payload["pre_dr_setup_tns_ps"] = final.setup_tns_ps
            payload["pre_dr_hold_wns_ps"] = final.hold_wns_ps
            payload["pre_dr_hold_tns_ps"] = final.hold_tns_ps
            payload["pre_dr_drv_slew"] = final.drv_slew
            payload["pre_dr_drv_cap"] = final.drv_cap
            payload["pre_dr_drv_fanout"] = final.drv_fanout
        else:
            payload["setup_wns_ps"] = final.setup_wns_ps
            payload["setup_tns_ps"] = final.setup_tns_ps
            payload["hold_wns_ps"] = final.hold_wns_ps
            payload["hold_tns_ps"] = final.hold_tns_ps
            payload["drv_slew"] = final.drv_slew
            payload["drv_cap"] = final.drv_cap
            payload["drv_fanout"] = final.drv_fanout
        payload["legal"] = final.legal
        payload["legal_violations"] = final.legal_violations
        payload["alive_insts"] = final.alive_insts
        payload["area_um2"] = final.area_um2
        payload["wirelength_dbu"] = final.wirelength_dbu
        payload["gr_overflow"] = final.gr_overflow
    return payload


def build_step_metrics(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    """Build and persist ``StepMetrics`` from ``ecc-placeopt`` telemetry JSON."""
    telemetry = parse_telemetry_json(placeopt_telemetry_path(step))
    if telemetry is None:
        from chipcompiler.tools.ecc.metrics import build_metrics_legalization

        return build_metrics_legalization(workspace, step)

    metrics_path = step.analysis.metrics or ""
    metrics = StepMetrics(
        path=metrics_path,
        data=telemetry_to_metrics_dict(step, telemetry),
    )
    if metrics_path:
        Path(metrics_path).parent.mkdir(parents=True, exist_ok=True)
        save_metrics(metrics)
    return metrics
