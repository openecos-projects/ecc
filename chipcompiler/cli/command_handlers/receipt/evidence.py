"""Allowlisted projections only. Never export free-form logs, paths or checklist text."""

import re
from pathlib import Path

from chipcompiler.analysis.diagnostics.evidence import (
    checklist_items,
    checklist_status,
    item_blocked,
    qor_score,
    step_status,
)
from chipcompiler.analysis.diagnostics.qor import read_workspace_qor
from chipcompiler.analysis.qor.metrics_contract import (
    QOR_METRICS_SCHEMA_VERSION,
    index_metric_records,
)
from chipcompiler.analysis.qor.summary_contract import summary_gates, summary_quality_status
from chipcompiler.data.artifacts.names import QOR_SUMMARY_FILENAME
from chipcompiler.data.artifacts.read import ENGINEERING_SNAPSHOT_MAX_BYTES, read_workspace_artifact
from chipcompiler.data.checklist import workspace_checklist_path
from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.data.workspace.paths import workspace_config_paths
from chipcompiler.diagnostics.core.privacy import contains_secret_or_sentinel
from chipcompiler.tools.ecc.builder import QOR_METRICS_FILENAME
from chipcompiler.tools.ecc.emir_artifacts import technology_is_synthetic
from chipcompiler.utility.json import JsonObject, finite_number


def identifier(value: object) -> str | None:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}", value)
        and not contains_secret_or_sentinel(value)
    ):
        return value
    return None


def artifact(root: Path, name: str | Path) -> dict:
    return read_workspace_artifact(root, root / name, ENGINEERING_SNAPSHOT_MAX_BYTES).data or {}


def evidence_scope(workspace: Path, steps: list[dict], skips: list[str]) -> dict:
    checklist = artifact(workspace, workspace_checklist_path(workspace))
    technology = artifact(workspace, workspace_config_paths(workspace)["emir"]).get(
        "technology_file_path"
    )
    synthetic = isinstance(technology, str) and technology_is_synthetic(technology)
    attention = []
    skipped = list(skips)
    for item in checklist_items(checklist):
        key = identifier(item.get("id")) or "unknown"
        state = item.get("state", item.get("status"))
        if state == "skipped":
            skipped.append(key)
        if item_blocked(item) or state in ("warning", "attention", "failed", "fail", "unavailable"):
            attention.append(key)
        if key == "quality.emir.technology" and state == "warning":
            synthetic = True
        if item.get("step") == "emir" or "emir" in key.lower():
            summary = str(item.get("summary", "")).lower()
            synthetic |= "synthetic" in summary or "placeholder" in summary
    for step in steps:
        if step_status(step) == "skipped":
            skipped.append(step["name"])
        projection = JsonObject(step.get("checklist_status"))
        if projection.get("status") in ("attention", "blocked"):
            attention.extend(
                identifier(key) or "unknown" for key in projection.get_list("failed_items")
            )
    return {
        "checklistStatus": checklist_status(checklist) if checklist else "unavailable",
        "attentionItems": list(dict.fromkeys(attention)),
        "skippedChecks": list(dict.fromkeys(skipped)),
        "emir": "Synthetic EMIR technology, exploratory results only."
        if synthetic
        else "EMIR technology provenance unverified.",
        "signoff": "This receipt is NOT a foundry signoff approval. "
        "All required signoff evidence must pass and be reviewed separately.",
    }


_METRICS = (
    "sta_setup_wns",
    "sta_setup_tns",
    "sta_hold_wns",
    "sta_hold_tns",
    "drc_count",
    "lvs_count",
    "synthesis_cell_area",
    "std_cell_area",
    "core_area",
    "die_area",
)


def qor_summary(workspace: Path, steps: list[dict]) -> dict:
    saved = read_workspace_qor(workspace, allow_legacy=True)
    summary = artifact(workspace, Path("home") / QOR_SUMMARY_FILENAME)
    score = saved["score"] if saved["availability"] != "missing" else qor_score(summary)
    values = {key: finite_number(summary.get(key)) for key in _METRICS}
    status = {}
    for step in steps:
        if step_status(step) not in ("success", "passed"):
            continue
        try:
            analysis = Path(recorded_step_directory(step)) / "analysis"
        except ValueError:
            continue
        name, tool = step["name"], step.get("tool")
        report = artifact(workspace, analysis / QOR_SUMMARY_FILENAME)
        if report.get("step", name) == name and report.get("tool", tool) == tool:
            if isinstance(report.get("quality_status"), str) and (
                verdict := summary_quality_status(report)
            ):
                status[name] = verdict
            for gate in summary_gates(report):
                for metric in JsonObject(gate).get_list("metrics"):
                    key = JsonObject(metric).get_str("id")
                    if key in values:
                        values[key] = JsonObject(metric).get_number("actual")
        metrics = JsonObject(artifact(workspace, analysis / QOR_METRICS_FILENAME))
        if (
            metrics.get("schema_version") != QOR_METRICS_SCHEMA_VERSION
            or metrics.get("step", name) != name
            or metrics.get("tool", tool) != tool
            or metrics.get("status", "success") != "success"
        ):
            continue
        invalid = metrics.get_obj("integrity").get_list("invalid_metric_source_ids")
        index = index_metric_records(metrics.get_list("metrics"))
        for key in values.keys() & index.records.keys():
            if not index.error and key not in index.conflicts and key not in invalid:
                values[key] = finite_number(index.records[key].get("value"))
    # A cached project summary can outlive a reset or skipped signoff step.
    for step in steps:
        if step_status(step) not in ("success", "passed") and step["name"] in ("sta", "drc", "lvs"):
            for key in values:
                if key.startswith(step["name"] + "_"):
                    values[key] = None
    return {"score": score, "qualityByStep": status, **values}
