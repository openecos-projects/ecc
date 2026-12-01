"""What a finished step recorded in its directory, for the run event log.

* the metrics its analysis computed (the step's ``analysis.qor_metrics``);
* the parameters that fed it and did not come from the defaults
  (``params.json``, see ``chipcompiler.params.evidence``);
* the decisions its tool made on its own (``chipcompiler.data.step.notices``).

A file that is missing or unreadable gives nothing: a report never fails a step.
"""

from pathlib import Path
from typing import Any

from chipcompiler.data.step.notices import Notice, step_notices
from chipcompiler.utility import json_read


def step_metrics(metrics_file: str | Path | None) -> list[dict[str, Any]]:
    """The step's metrics, each ``{"id", "value", "unit"}``."""
    if not metrics_file:
        return []
    payload = json_read(metrics_file)
    metrics = payload.get("metrics")
    return [
        {"id": metric.get("id"), "value": metric.get("value"), "unit": metric.get("unit")}
        for metric in (metrics if isinstance(metrics, list) else [])
        if isinstance(metric, dict) and metric.get("id")
    ]


def changed_parameters(step_directory: str | Path) -> list[dict[str, Any]]:
    """The parameters that fed the step from a project, workspace or run setting."""
    from chipcompiler.params.evidence import EVIDENCE_FILE

    payload = json_read(Path(step_directory) / EVIDENCE_FILE)
    parameters = payload.get("parameters")
    return [
        parameter
        for parameter in (parameters if isinstance(parameters, list) else [])
        if isinstance(parameter, dict) and parameter.get("source") != "default"
    ]


def tool_notices(log_file: str | Path | None) -> list[Notice]:
    if not log_file:
        return []
    try:
        text = Path(log_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return step_notices(text.splitlines())
