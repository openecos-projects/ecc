#!/usr/bin/env python
from pathlib import Path

from chipcompiler.analysis.qor.power import read_sta_power_summary_json
from chipcompiler.data.artifacts.names import POST_SYNTHESIS_STA_CORNER, STA_POWER_SUMMARY_FILENAME
from chipcompiler.data.step import StepMetrics
from chipcompiler.data.workspace.layout import YosysStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.metrics import save_step_metrics
from chipcompiler.tools.ecc.qor_gates import qor_number
from chipcompiler.utility import dict_to_str, json_read


def build_step_metrics(workspace: Workspace, step: YosysStep) -> StepMetrics | None:
    """
    Build and persist synthesis metrics from Yosys stat JSON.
    Args:
        workspace (Workspace): The current workspace.
        step (WorkspaceStep): The synthesis step to extract metrics from.
    Returns:
        StepMetrics: The populated step metrics object, or None if not available.
    """
    step_metrics = StepMetrics()
    step_metrics.path = step.analysis.metrics or ""

    stat_json_path = step.feature.stat or ""
    data = json_read(stat_json_path)
    if not data:
        return None

    design_data = data.get("design", {})

    if not isinstance(design_data, dict):
        return None
    metrics: dict = {"Tool": step.tool}
    for key, field in (
        ("Cell number", "num_cells"),
        ("Cell area", "area"),
        ("Wire number", "num_wires"),
        ("Port number", "num_port_bits"),
    ):
        number = qor_number(design_data.get(field))
        if number is not None and number >= 0:
            metrics[key] = round(number, 2) if field == "area" else number

    power_summary = (
        read_sta_power_summary_json(
            Path(step.feature.dir) / POST_SYNTHESIS_STA_CORNER / STA_POWER_SUMMARY_FILENAME
        )
        if step.feature.dir
        else None
    )
    if power_summary is not None:
        metrics.update(
            {
                "Power internal [uW]": power_summary.internal_uw,
                "Power switching [uW]": power_summary.switching_uw,
                "Power dynamic [uW]": power_summary.dynamic_uw,
                "Power leakage [uW]": power_summary.leakage_uw,
            }
        )

    step_metrics.data = metrics

    report = (
        f"{step.name} synthesis metrics from yosys stat. "
        f"Total cells: {metrics.get('Cell number', 'unavailable')}, "
        f"Area: {metrics.get('Cell area', 'unavailable')}"
    )
    step_metrics.report.append(("", report))

    workspace.logger.info("\nmetrics - \n%s", dict_to_str(step_metrics.data))

    if save_step_metrics(workspace, step, step_metrics):
        return step_metrics
    return None


def add_synthesis_run_facts(workspace: Workspace, step: YosysStep) -> bool:
    """Enrich the workspace copy after completion without re-extracting synthesis metrics."""
    from chipcompiler.tools.ecc.measurements.publication import save_qor_metrics, save_qor_summary
    from chipcompiler.tools.ecc.measurements.records import add_run_facts

    metrics = json_read(step.analysis.qor_metrics or "")
    if not metrics:
        return False
    add_run_facts(step, metrics)
    step_metrics = StepMetrics()
    return save_qor_metrics(
        workspace, step, step_metrics, qor_metrics=metrics
    ) and save_qor_summary(workspace, step, step_metrics, qor_metrics=metrics)
