"""Keep optimization observations separate from route and signoff QoR."""

from typing import TYPE_CHECKING

from chipcompiler.data.step import StepMetrics
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace

from .config import analysis_path
from .telemetry import parse_telemetry_file

if TYPE_CHECKING:
    from chipcompiler.tools.ecc.subflow import EccSubFlow


def build_step_metrics(
    workspace: Workspace, step: EccStep, subflow: "EccSubFlow | None" = None
) -> StepMetrics | None:
    from chipcompiler.tools.ecc import metrics as ecc_metrics

    metrics = ecc_metrics.build_step_metrics(workspace=workspace, step=step, subflow=subflow)
    path = analysis_path(step, "telemetry.json")
    if metrics is None or not path.is_file():
        return metrics
    telemetry = parse_telemetry_file(path)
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
