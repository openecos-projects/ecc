from pathlib import Path

from chipcompiler.data.artifacts.names import STA_QOR_SUMMARY_FILENAME
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.measurements.corners import STA_TIMING_NEAR_FAIL_SLACK_NS
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)
from chipcompiler.utility import json_read, json_write


def _sta_path_group_metrics(summaries, corner_contexts: dict[str, dict] | None = None) -> dict:
    corner_contexts = corner_contexts or {}
    records = []
    for summary in summaries:
        payload = json_read(summary.path)
        path_groups = payload.get("path_groups", []) if isinstance(payload, dict) else []
        if not isinstance(path_groups, list):
            continue
        for path_group in path_groups:
            if not isinstance(path_group, dict):
                continue
            name = path_group.get("name")
            if not isinstance(name, str) or not name:
                continue
            record = {
                "corner": summary.corner,
                "path_group": name,
                "source_file": str(summary.path),
            }
            context = corner_contexts.get(summary.corner)
            if isinstance(context, dict):
                record["corner_context"] = context
            for analysis_type, fields in (
                ("setup", ("wns", "tns", "nvp", "frequency_mhz")),
                ("hold", ("wns", "tns", "nvp")),
            ):
                analysis = path_group.get(analysis_type)
                analysis = analysis if isinstance(analysis, dict) else {}
                values = {
                    field: number
                    for field in fields
                    if (number := _qor_number(analysis.get(field))) is not None
                }
                if values:
                    record[analysis_type] = values
            records.append(record)

    records.sort(key=lambda record: (record["path_group"], record["corner"]))
    aggregates = []
    for name in sorted({record["path_group"] for record in records}):
        group_records = [record for record in records if record["path_group"] == name]
        aggregate = {
            "path_group": name,
            "corner_count": len(group_records),
        }
        for analysis_type, fields in (
            ("setup", ("wns", "tns", "frequency_mhz", "nvp")),
            ("hold", ("wns", "tns", "nvp")),
        ):
            analysis = {}
            for field in fields:
                values = [
                    (record, record.get(analysis_type, {}).get(field))
                    for record in group_records
                    if _qor_number(record.get(analysis_type, {}).get(field)) is not None
                ]
                if not values:
                    continue
                if field == "nvp":
                    analysis["nvp_total"] = sum(value for _, value in values)
                    continue
                worst_record, worst_value = min(values, key=lambda item: item[1])
                key = "minimum_frequency_mhz" if field == "frequency_mhz" else f"worst_{field}"
                analysis[key] = worst_value
                analysis[f"{key}_corner"] = worst_record["corner"]
            if analysis:
                aggregate[analysis_type] = analysis
        aggregates.append(aggregate)

    return {
        "schema_version": 1,
        "source_files": [str(summary.path) for summary in summaries],
        "records": records,
        "path_groups": aggregates,
    }


def _sta_timing_issue_source_file(step: WorkspaceStep, path: Path) -> str:
    if step.directory is None:
        return str(path)
    try:
        return path.relative_to(step.directory).as_posix()
    except (TypeError, ValueError):
        return str(path)


def _sta_timing_artifact_paths_payload(step: WorkspaceStep, timing_artifacts) -> list[dict]:
    report_root = step.report.dir
    artifact_paths = []
    for artifact in sorted(timing_artifacts, key=lambda artifact: artifact.corner):
        feature_dir = artifact.path.parent
        report_dir = Path(report_root) / artifact.corner if report_root else None
        artifact_paths.append(
            {
                "corner": artifact.corner,
                "report_dir": (
                    _sta_timing_issue_source_file(step, report_dir)
                    if report_dir is not None
                    else ""
                ),
                "feature_dir": _sta_timing_issue_source_file(step, feature_dir),
                "qor_summary_file": _sta_timing_issue_source_file(
                    step,
                    feature_dir / STA_QOR_SUMMARY_FILENAME,
                ),
                "timing_paths_file": _sta_timing_issue_source_file(step, artifact.path),
            }
        )
    return artifact_paths


STA_TIMING_ISSUES_MAX_COUNT = 500
STA_TIMING_DOMINANT_STAGES_MAX_COUNT = 8


def _sta_timing_issues_payload(
    workspace: Workspace,
    step: WorkspaceStep,
    timing_artifacts,
    expected_paths: list[tuple[str, Path]],
) -> dict:
    issues = []
    source_files = []
    for artifact in timing_artifacts:
        source_file = _sta_timing_issue_source_file(step, artifact.path)
        source_files.append(source_file)
        for timing_path in artifact.paths:
            slack = _qor_number(timing_path.get("slack_ns"))
            if slack is None or slack >= STA_TIMING_NEAR_FAIL_SLACK_NS:
                continue
            stages = [stage for stage in timing_path.get("stages", []) if isinstance(stage, dict)]
            sorted_stages = sorted(
                stages,
                key=lambda stage: (
                    -(_qor_number(stage.get("incremental_delay_ns")) or 0.0),
                    str(stage.get("pin", "")),
                ),
            )
            dominant_stages = sorted_stages[:STA_TIMING_DOMINANT_STAGES_MAX_COUNT]
            analysis_type = timing_path["analysis_type"]
            path_id = timing_path["path_id"]
            launch_clock_delay = _qor_number(timing_path.get("launch_clock_network_delay_ns"))
            capture_clock_delay = _qor_number(timing_path.get("capture_clock_network_delay_ns"))
            issues.append(
                {
                    "issue_id": f"sta_timing:{artifact.corner}:{analysis_type}:{path_id}",
                    "severity": "critical" if slack < 0 else "warning",
                    "corner": artifact.corner,
                    "analysis_type": analysis_type,
                    "path_group": timing_path["path_group"],
                    "start_point": timing_path["start_point"],
                    "end_point": timing_path["end_point"],
                    "launch_clock": timing_path["launch_clock"],
                    "capture_clock": timing_path["capture_clock"],
                    "check_type": timing_path["check_type"],
                    "slack_ns": slack,
                    "arrival_ns": _qor_number(timing_path.get("arrival_ns")),
                    "required_ns": _qor_number(timing_path.get("required_ns")),
                    "cppr_ns": _qor_number(timing_path.get("cppr_ns")),
                    "launch_clock_network_delay_ns": launch_clock_delay,
                    "capture_clock_network_delay_ns": capture_clock_delay,
                    "clock_network_delay_delta_ns": (
                        capture_clock_delay - launch_clock_delay
                        if launch_clock_delay is not None and capture_clock_delay is not None
                        else None
                    ),
                    "source_file": source_file,
                    "dominant_stages": dominant_stages,
                    "total_stage_count": len(stages),
                    "stages_truncated": len(stages) > len(dominant_stages),
                }
            )

    loaded_corners = {artifact.corner for artifact in timing_artifacts}
    missing_corners = sorted(corner for corner, _ in expected_paths if corner not in loaded_corners)
    issues.sort(
        key=lambda issue: (
            issue["slack_ns"],
            issue["corner"],
            issue["analysis_type"],
            issue["issue_id"],
        )
    )
    total_issue_count = len(issues)
    bounded_issues = issues[:STA_TIMING_ISSUES_MAX_COUNT]
    return {
        "schema_version": 1,
        "tool": "ecc",
        "step": StepEnum.STA.value,
        "design": workspace.design.name,
        "near_fail_slack_ns": STA_TIMING_NEAR_FAIL_SLACK_NS,
        "source_files": sorted(source_files),
        "artifact_paths": _sta_timing_artifact_paths_payload(step, timing_artifacts),
        "missing_corners": missing_corners,
        "total_issue_count": total_issue_count,
        "issues_truncated": total_issue_count > len(bounded_issues),
        "issues": bounded_issues,
    }


def _save_sta_timing_issues(
    workspace: Workspace,
    step: WorkspaceStep,
    timing_artifacts,
    expected_paths: list[tuple[str, Path]],
) -> bool:
    output_path = getattr(step.analysis, "sta_timing_issues", None)
    if output_path is None:
        return True
    return json_write(
        file_path=output_path,
        data=_sta_timing_issues_payload(
            workspace=workspace,
            step=step,
            timing_artifacts=timing_artifacts,
            expected_paths=expected_paths,
        ),
        indent=None,
    )
