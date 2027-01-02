from collections import defaultdict
from collections.abc import Sequence
from operator import itemgetter
from pathlib import Path
from typing import Literal

from chipcompiler.analysis.qor.sta import (
    StaQorSummary,
    positive_frequency_mhz,
    sta_violation_coverage,
)
from chipcompiler.data.artifacts.names import STA_QOR_SUMMARY_FILENAME
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.measurements.corners import STA_TIMING_NEAR_FAIL_SLACK_NS
from chipcompiler.tools.ecc.qor_gates import (
    qor_number as _qor_number,
)
from chipcompiler.utility import json_read, json_write

_FREQUENCY_FIELDS = frozenset({"frequency_mhz", "reg2reg_frequency_mhz"})
_PATH_GROUP_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("setup", ("wns", "tns", "nvp", "frequency_mhz", "reg2reg_frequency_mhz")),
    ("hold", ("wns", "tns", "nvp")),
)
_AGGREGATE_KEYS = {
    "frequency_mhz": "minimum_frequency_mhz",
    "reg2reg_frequency_mhz": "minimum_reg2reg_frequency_mhz",
}


def _path_group_value(field: str, raw: object) -> int | float | None:
    if field in _FREQUENCY_FIELDS:
        return positive_frequency_mhz(raw)
    return _qor_number(raw)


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
            for analysis_type, fields in _PATH_GROUP_FIELDS:
                analysis = path_group.get(analysis_type)
                analysis = analysis if isinstance(analysis, dict) else {}
                values = {
                    field: number
                    for field in fields
                    if (number := _path_group_value(field, analysis.get(field))) is not None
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
        for analysis_type, fields in _PATH_GROUP_FIELDS:
            analysis = {}
            for field in fields:
                values = [
                    (record, number)
                    for record in group_records
                    if (
                        number := _path_group_value(field, record.get(analysis_type, {}).get(field))
                    )
                    is not None
                ]
                if not values:
                    continue
                if field == "nvp":
                    analysis["nvp_total"] = sum(value for _, value in values)
                    continue
                worst_record, worst_value = min(values, key=lambda item: item[1])
                key = _AGGREGATE_KEYS.get(field, f"worst_{field}")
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


def _sta_report_dir(step: WorkspaceStep, corner: str) -> Path | None:
    report = getattr(step, "report", None)
    return Path(report.dir) / corner if report and report.dir else None


def _sta_timing_artifact_paths_payload(step: WorkspaceStep, timing_artifacts) -> list[dict]:
    artifact_paths = []
    for artifact in sorted(timing_artifacts, key=lambda artifact: artifact.corner):
        feature_dir = artifact.path.parent
        report_dir = _sta_report_dir(step, artifact.corner)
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
    summaries: Sequence[StaQorSummary] = (),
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

    artifacts = {artifact.corner: artifact for artifact in timing_artifacts}
    missing_corners = sorted(corner for corner, _ in expected_paths if corner not in artifacts)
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
    # All negative paths are in the sorted issues, even beyond the presentation cap.
    details = defaultdict(list)
    for index, issue in enumerate(issues):
        if issue["slack_ns"] >= 0:
            break
        detail = {key: issue[key] for key in ("path_group", "start_point", "end_point", "slack_ns")}
        if index < len(bounded_issues):
            detail["issue_id"] = issue["issue_id"]
        details[issue["corner"], issue["analysis_type"]].append(detail)

    by_corner = {summary.corner: summary for summary in summaries}
    expected_corners = {corner for corner, _ in expected_paths}
    coverage = []
    violating_endpoints = []
    for corner in sorted(by_corner.keys() | artifacts.keys() | expected_corners):
        summary = by_corner.get(corner)
        report_dir = _sta_report_dir(step, corner)
        analyses: tuple[tuple[Literal["setup", "hold"], int | None], ...] = (
            ("setup", summary.setup_nvp if summary else None),
            ("hold", summary.hold_nvp if summary else None),
        )
        for analysis_type, total in analyses:
            entries, row = sta_violation_coverage(
                corner,
                analysis_type,
                report_dir,
                artifacts.get(corner),
                total,
                details[corner, analysis_type],
            )
            coverage.append(row)
            violating_endpoints.extend(entries)
    violating_endpoints.sort(
        key=itemgetter("slack_ns", "corner", "analysis_type", "path_group", "end_point")
    )
    totals = [row["total_violating_endpoints"] for row in coverage]
    details_truncated = total_issue_count > len(bounded_issues) or any(
        row["details_truncated"] for row in coverage
    )
    endpoints_truncated = any(row["endpoints_truncated"] for row in coverage)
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
        "issues_truncated": details_truncated or endpoints_truncated,
        "details_truncated": details_truncated,
        "issues": bounded_issues,
        "total_violating_endpoints": sum(totals) if totals and None not in totals else None,
        "reported_violating_endpoints": len(violating_endpoints),
        "endpoints_truncated": endpoints_truncated,
        "coverage": coverage,
        "violating_endpoints": violating_endpoints,
    }


def _save_sta_timing_issues(
    workspace: Workspace,
    step: WorkspaceStep,
    timing_artifacts,
    expected_paths: list[tuple[str, Path]],
    summaries: Sequence[StaQorSummary] = (),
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
            summaries=summaries,
        ),
        indent=None,
    )
