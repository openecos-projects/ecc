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
    from chipcompiler.tools.ecc.metrics import build_step_metrics as ecc_build_step_metrics

    metrics = ecc_build_step_metrics(workspace=workspace, step=step, subflow=subflow)
    path = analysis_path(step, "telemetry.json")
    if metrics is None or not path.is_file():
        return metrics
    telemetry = parse_telemetry_file(path)
    if telemetry.gr_overflow is not None:
        metrics.data["placeopt_gr_overflow"] = telemetry.gr_overflow
    if telemetry.stages:
        last = telemetry.stages[-1]
        prefix = "placeopt_pre_dr_" if telemetry.metrics_stage == "pre_dr" else "placeopt_"
        for name in ("setup_wns_ns", "setup_tns_ns", "hold_wns_ns", "hold_tns_ns"):
            value = getattr(last, name)
            if value is not None:
                metrics.data[prefix + name] = value
    return metrics
