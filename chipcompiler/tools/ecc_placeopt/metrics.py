"""Keep optimization observations separate from signoff timing while publishing routing facts."""

import math
from typing import TYPE_CHECKING

from chipcompiler.analysis.qor.evidence import feature_data
from chipcompiler.data.step import StepMetrics
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace

from .config import analysis_path
from .telemetry import PlaceOptTelemetry, parse_telemetry_file

if TYPE_CHECKING:
    from chipcompiler.tools.ecc.subflow import EccSubFlow


def _placeopt_routing_facts(telemetry: PlaceOptTelemetry) -> dict[str, object] | None:
    has_dr = any(
        value is not None
        for value in (
            telemetry.dr_total_violations,
            telemetry.dr_patch_count,
            telemetry.dr_wirelength_um,
            telemetry.dr_via_count,
        )
    )
    gr_overflow = (
        telemetry.gr_overflow
        if telemetry.gr_overflow is not None and telemetry.gr_overflow >= 0
        else None
    )
    if not has_dr and gr_overflow is None:
        return None
    facts: dict[str, object] = {
        "source": "placeopt",
        "stage_measured": {"DR": has_dr, "LA": gr_overflow is not None},
        "wirelength_unit": "um",
    }
    if has_dr:
        dr_row: dict[str, object] = {"iter": 0}
        if telemetry.dr_total_violations is not None:
            dr_row["total_violation_num"] = telemetry.dr_total_violations
        if telemetry.dr_patch_count is not None:
            dr_row["total_patch_num"] = telemetry.dr_patch_count
        if telemetry.dr_wirelength_um is not None:
            dr_row["total_wire_length"] = telemetry.dr_wirelength_um
        if telemetry.dr_via_count is not None:
            dr_row["total_via_num"] = telemetry.dr_via_count
        if telemetry.dr_within_net_violations is not None:
            dr_row["within_net_violations"] = telemetry.dr_within_net_violations
        if telemetry.dr_among_net_violations is not None:
            dr_row["among_net_violations"] = telemetry.dr_among_net_violations
        if telemetry.dr_drc_clean is not None:
            dr_row["drc_clean"] = telemetry.dr_drc_clean
        facts["committed_dr_iter"] = 0
        facts["DR"] = [dr_row]
    if gr_overflow is not None:
        # route_la_total_overflow has unit "count"; ceil preserves non-zero congestion.
        facts["LA"] = {"total_overflow": math.ceil(gr_overflow)}
    return facts


def build_step_metrics(
    workspace: Workspace, step: EccStep, subflow: "EccSubFlow | None" = None
) -> StepMetrics | None:
    from chipcompiler.tools.ecc import metrics as ecc_metrics

    path = analysis_path(step, "telemetry.json")
    telemetry = parse_telemetry_file(path) if path.is_file() else None
    if telemetry is not None and step.name == StepEnum.ROUTING.value and step.feature.step:
        existing = feature_data(step, step.feature.step)
        existing_route = (
            existing.get(StepEnum.ROUTING.value) if isinstance(existing, dict) else None
        )
        if existing_route is None or (
            isinstance(existing_route, dict) and existing_route.get("source") == "placeopt"
        ):
            routing_facts = _placeopt_routing_facts(telemetry)
            if routing_facts is not None:
                step.feature.step.parent.mkdir(parents=True, exist_ok=True)
                if not ecc_metrics.save_step_feature_facts(
                    step, StepEnum.ROUTING.value, routing_facts
                ):
                    raise OSError(f"Cannot save PlaceOpt routing facts to {step.feature.step}")

    metrics = ecc_metrics.build_step_metrics(workspace=workspace, step=step, subflow=subflow)
    if metrics is None or telemetry is None:
        return metrics
    extra: dict[str, float] = {}
    if telemetry.gr_overflow is not None:
        extra["placeopt_gr_overflow"] = telemetry.gr_overflow
    if telemetry.stages:
        last = telemetry.stages[-1]
        prefix = "placeopt_pre_dr_" if telemetry.metrics_stage == "pre_dr" else "placeopt_"
        for name in ("setup_wns_ns", "setup_tns_ns", "hold_wns_ns", "hold_tns_ns"):
            value = getattr(last, name)
            if value is not None:
                extra[prefix + name] = value
    if not extra:
        return metrics

    metrics.data.update(extra)
    if step.feature.step is not None:
        step.feature.step.parent.mkdir(parents=True, exist_ok=True)
        if not ecc_metrics.save_step_feature_facts(step, "placeopt", extra):
            raise OSError(f"Cannot save PlaceOpt observations to {step.feature.step}")
    if step.analysis.qor_metrics is not None and not ecc_metrics.save_step_metrics(
        workspace, step, metrics
    ):
        raise OSError(f"Cannot save PlaceOpt QoR for {step.name}")
    return metrics
