from chipcompiler.data.step import StepMetrics
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.measurements.hotspots import build_qor_hotspots_payload
from chipcompiler.tools.ecc.measurements.records import build_qor_metrics_payload
from chipcompiler.tools.ecc.measurements.summary import build_qor_summary_payload
from chipcompiler.utility import json_write


def save_qor_metrics(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> bool:
    qor_metrics_path = step.analysis.qor_metrics
    if qor_metrics_path is None:
        return True

    payload = (
        qor_metrics
        if qor_metrics is not None
        else build_qor_metrics_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
        )
    )
    return json_write(
        file_path=qor_metrics_path,
        data=payload,
        indent=None,
    )


def save_qor_summary(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> bool:
    qor_summary_path = step.analysis.qor_summary
    if qor_summary_path is None:
        return True

    return json_write(
        file_path=qor_summary_path,
        data=build_qor_summary_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
            qor_metrics=qor_metrics,
        ),
        indent=2,
    )


def save_qor_hotspots(
    workspace: Workspace,
    step: WorkspaceStep,
    step_metrics: StepMetrics,
    *,
    qor_metrics: dict | None = None,
) -> bool:
    qor_hotspots_path = step.analysis.qor_hotspots
    if qor_hotspots_path is None:
        return True

    return json_write(
        file_path=qor_hotspots_path,
        data=build_qor_hotspots_payload(
            workspace=workspace,
            step=step,
            step_metrics=step_metrics,
            qor_metrics=qor_metrics,
        ),
        indent=2,
    )
