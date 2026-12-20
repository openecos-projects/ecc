#!/usr/bin/env python
from chipcompiler.data.step import StepMetrics, load_metrics, save_metrics
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep


class StepMetricsBuilder:
    """
    A class to hold various analysis metrics for chip designs.
    """

    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def load(self, step: WorkspaceStep) -> StepMetrics:
        """
        Load step metrics from the step analysis metrics file.
        """
        if step.analysis.metrics is None:
            raise ValueError(f"step {step.name!r} has no analysis metrics path")
        step_metrics = load_metrics(step.analysis.metrics)
        return step_metrics

    def save(self, step: WorkspaceStep, step_metrics: StepMetrics) -> bool:
        """
        save step metrics to the step analysis metrics file.
        """

        return save_metrics(step_metrics)
