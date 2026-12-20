"""Stale cleanup and bounded summary publication for LVS artifacts."""

from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import JsonReadError, json_read_strict, json_write
from chipcompiler.utility.compressed_io import compress_file_atomic, move_file_atomic
from chipcompiler.utility.path import optional_path

LVS_STEP_VIOLATION_PREVIEW_LIMIT = 100


def _unlink_file(path: Path | None) -> None:
    if path is not None and path.is_file():
        path.unlink()


def _lvs_reporter_dir(step: EccStep) -> Path | None:
    output_dir = optional_path((step.data.steps or {}).get(StepEnum.LVS.value))
    if output_dir is None:
        return None
    return output_dir / "lvs_reporter"


def _summarize_non_routing_supply(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    summary = raw.get("non_routing_supply_summary")
    if isinstance(summary, dict):
        return summary
    legacy = raw.get("non_routing_supply_terminals")
    if not isinstance(legacy, dict):
        return None
    by_net: Counter[str] = Counter()
    by_pin: Counter[str] = Counter()
    for terminal, net in legacy.items():
        if isinstance(net, str):
            by_net[net] += 1
        if isinstance(terminal, str):
            pin = terminal.rsplit("/", 1)[-1]
            by_pin[pin] += 1
    return {
        "total": len(legacy),
        "by_net": dict(sorted(by_net.items())),
        "by_pin": dict(sorted(by_pin.items())),
    }


def _strip_violation_geometry(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    return {key: value for key, value in item.items() if key not in {"shapes", "coordinates"}}


def build_lvs_step_summary(
    raw: Mapping[str, Any],
    *,
    detail_artifact: str | None = None,
    preview_limit: int = LVS_STEP_VIOLATION_PREVIEW_LIMIT,
) -> dict[str, Any] | None:
    """Build a bounded summary payload for ``feature/lvs.step.json``."""
    violations = raw.get("violations")
    if not isinstance(violations, list):
        return None

    raw_count = raw.get("violation_count")
    if (
        isinstance(raw_count, int)
        and not isinstance(raw_count, bool)
        and raw_count >= len(violations)
    ):
        violation_count = raw_count
    else:
        violation_count = len(violations)

    by_type: Counter[str] = Counter()
    for item in violations:
        if isinstance(item, dict):
            vtype = item.get("type")
            if isinstance(vtype, str) and vtype:
                by_type[vtype] += 1

    preview = [_strip_violation_geometry(item) for item in violations[:preview_limit]]
    summary: dict[str, Any] = {
        "entity": raw.get("entity", []) if isinstance(raw.get("entity"), list) else [],
        "connectivity": (
            raw.get("connectivity", []) if isinstance(raw.get("connectivity"), list) else []
        ),
        "violation_count": violation_count,
        "violation_summary": dict(sorted(by_type.items())),
        "violations": preview,
        "violations_truncated": violation_count > len(preview),
    }
    non_routing_summary = _summarize_non_routing_supply(raw)
    if non_routing_summary is not None:
        summary["non_routing_supply_summary"] = non_routing_summary
    if detail_artifact:
        summary["detail_artifact"] = detail_artifact
    return summary


def wipe_stale_lvs_outputs(step: EccStep) -> None:
    """Remove native and published LVS outputs before a run so old reports cannot survive."""
    _unlink_file(optional_path(step.report.step))
    feature = optional_path(step.feature.step)
    _unlink_file(feature)
    if feature:
        _unlink_file(feature.with_name("lvs_detail.json.gz"))
        _unlink_file(feature.with_name("lvs_detail.json"))
    reporter_dir = _lvs_reporter_dir(step)
    if reporter_dir is not None:
        _unlink_file(reporter_dir / "ilvs.rpt")
        _unlink_file(reporter_dir / "ilvs.json")
        _unlink_file(reporter_dir / "ilvs.gdisplay")


def copy_lvs_outputs(workspace: Workspace, step: EccStep) -> bool:
    """Publish LVS outputs; return True only when a fresh valid ilvs.json is summarized."""
    report_target = optional_path(step.report.step)
    feature_target = optional_path(step.feature.step)
    _unlink_file(report_target)
    _unlink_file(feature_target)

    reporter_dir = _lvs_reporter_dir(step)
    if reporter_dir is None or not reporter_dir.is_dir():
        return False

    report_source = reporter_dir / "ilvs.rpt"
    feature_source = reporter_dir / "ilvs.json"
    if feature_target is None or not feature_source.is_file():
        if report_target is not None and report_source.is_file():
            move_file_atomic(report_source, report_target)
            workspace.logger.info("Published LVS report %s to %s", report_source, report_target)
        return False
    try:
        raw = json_read_strict(feature_source)
    except (OSError, JsonReadError):
        if report_target is not None and report_source.is_file():
            move_file_atomic(report_source, report_target)
            workspace.logger.info("Published LVS report %s to %s", report_source, report_target)
        return False
    if not isinstance(raw, dict):
        if report_target is not None and report_source.is_file():
            move_file_atomic(report_source, report_target)
            workspace.logger.info("Published LVS report %s to %s", report_source, report_target)
        return False

    summary = build_lvs_step_summary(raw, detail_artifact="feature/lvs_detail.json.gz")
    if summary is None:
        if report_target is not None and report_source.is_file():
            move_file_atomic(report_source, report_target)
            workspace.logger.info("Published LVS report %s to %s", report_source, report_target)
        return False

    compress_file_atomic(feature_source, feature_target.with_name("lvs_detail.json.gz"))
    if not json_write(feature_target, summary, indent=2):
        return False
    feature_source.unlink(missing_ok=True)
    if report_target is not None and report_source.is_file():
        move_file_atomic(report_source, report_target)
        workspace.logger.info("Published LVS report %s to %s", report_source, report_target)
    workspace.logger.info("Published LVS summary from %s to %s", feature_source, feature_target)
    return True
