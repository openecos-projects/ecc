"""What a finished step recorded in its directory, for the run event log.

* the metrics its analysis computed (the step's ``analysis.qor_metrics``);
* the parameters that fed it and did not come from the defaults
  (``params.json``, see ``chipcompiler.params.evidence``).

A file that is missing or unreadable gives nothing: a report never fails a step.
"""

from pathlib import Path
from typing import Any

from chipcompiler.params.evidence import changed_parameters as changed_parameters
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
