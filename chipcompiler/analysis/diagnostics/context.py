"""Evidence belonging to one attempt. Never interpret a previous attempt's report."""

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.analysis.qor.metrics_contract import index_metric_records
from chipcompiler.data.artifacts.read import CHECKLIST_READ_MAX_BYTES
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.utility.bounded_json import read_bounded_json_object
from chipcompiler.utility.tool_log import LeveledLine


@dataclass
class StepDiagnosticContext:
    step_name: str
    message: str
    lines: list[str]
    leveled: list[LeveledLine]
    closing: list[LeveledLine]
    workspace_dir: Path | None = None
    step_dir: Path | None = None
    checklist_items: list[dict[str, Any]] = field(default_factory=list)
    qor_metrics: dict[str, dict[str, Any]] = field(default_factory=dict)
    feature_data: dict[str, Any] = field(default_factory=dict)
    resource_observation: Mapping[str, object] | None = None
    no_clock: bool = False
    report_text: str = ""
    stale_reports: list[str] = field(default_factory=list)

    def current_report(self, name: str, started_at: float) -> Path | None:
        if self.step_dir is None:
            return None
        path = self.step_dir / name
        try:
            if not path.resolve().is_relative_to((self.workspace_dir or self.step_dir).resolve()):
                return None
            stat = path.stat()
            if stat.st_mtime < started_at:
                self.stale_reports.append(name)
            elif path.is_file() and stat.st_size <= CHECKLIST_READ_MAX_BYTES:
                return path
        except (OSError, RuntimeError):
            pass
        return None

    def load_reports(self, started_at: float = 0) -> None:
        directory = self.step_dir
        if directory is None:
            return

        def read(name: str) -> dict[str, Any]:
            path = self.current_report(name, started_at)
            return (
                (read_bounded_json_object(path, CHECKLIST_READ_MAX_BYTES).data or {})
                if path
                else {}
            )

        checklist = read(CHECKLIST_FILENAME).get("checklist", [])
        if isinstance(checklist, list):
            self.checklist_items = [
                item
                for item in checklist
                if isinstance(item, dict) and item.get("step", self.step_name) == self.step_name
            ]
        payload = read("analysis/qor_metrics.json")
        metrics = payload.get("metrics")
        if (
            payload.get("schema_version") == 3
            and isinstance(metrics, list)
            and payload.get("step", self.step_name) == self.step_name
        ):
            index = index_metric_records(metrics)
            integrity = payload.get("integrity") or {}
            invalid = (
                integrity.get("invalid_metric_source_ids", [])
                if isinstance(integrity, dict)
                else []
            )
            if not index.error and isinstance(invalid, list):
                self.qor_metrics = {
                    k: v
                    for k, v in index.records.items()
                    if k not in index.conflicts and k not in invalid
                }
        feature = read(f"feature/{self.step_name}.step.json") or read("feature.json")
        if self.step_name == "drc" and not feature:
            feature = read("data/drc/drc_summary.json")
        if self.step_name == "lvs" and not feature:
            from chipcompiler.data.artifacts.resolvers import resolve_lvs_detail

            detail = resolve_lvs_detail(directory)
            current = self.current_report(detail.relative_to(directory).as_posix(), started_at)
            if current:
                feature = read_bounded_json_object(current, CHECKLIST_READ_MAX_BYTES).data or {}
        body = feature.get(self.step_name, feature)
        self.feature_data = body if isinstance(body, dict) else {}

        if self.step_name in {"drc", "lvs"}:
            path = self.current_report(f"report/{self.step_name}.rpt", started_at)
            if path:
                with suppress(OSError):
                    self.report_text = path.read_text(errors="replace")

        from .reports import clock_sinks, drc_marker, sta_scenarios

        if self.step_name == "cts" and (sinks := clock_sinks(self.feature_data)) is not None:
            self.feature_data["clock_sinks"] = sinks
        elif self.step_name == "sta":
            sta_scenarios(self, started_at)
        elif self.step_name == "drc":
            drc_marker(self, started_at)

    def terminal_text(self) -> str:
        details = [
            str(row.get("summary") or row.get("detail") or row.get("message") or "")
            for row in self.checklist_items
            if row.get("blocked")
        ]
        return "\n".join([*details, self.message, *(line.text for line in self.closing)])
