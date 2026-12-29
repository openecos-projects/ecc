from chipcompiler.data.step import StepMetrics
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace


def build_step_metrics(workspace: Workspace, step: EccStep) -> StepMetrics | None:
    from chipcompiler.tools.ecc.metrics import build_metrics_legalization

    return build_metrics_legalization(workspace, step)
