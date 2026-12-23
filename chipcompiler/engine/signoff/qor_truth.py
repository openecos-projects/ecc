"""Reconcile live checker metrics, configured STA corners and saved closure gates."""

from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Literal

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.analysis.qor.metrics_contract import QOR_METRICS_SCHEMA_VERSION
from chipcompiler.analysis.qor.summary_contract import gate_reason, summary_gates
from chipcompiler.data import (
    ADVISORY_FLOW_STEPS,
    LEC_STEP_TOOLS,
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.data.checklist import CHECKLIST_FILENAME, CHECKLIST_SCHEMA_VERSION
from chipcompiler.data.step import STEP_TOOLS, StepDirectories, recorded_step_directory
from chipcompiler.engine.signoff.lineage import SignoffLineageContext, signoff_flow_steps
from chipcompiler.engine.snapshot.limits import CHECKLIST_READ_MAX_BYTES, read_workspace_artifact
from chipcompiler.tools.ecc.builder import QOR_METRICS_FILENAME, QOR_SUMMARY_FILENAME
from chipcompiler.tools.ecc.sta_qor import (
    STA_CONFIG_PATH,
    STA_QOR_SUMMARY_FILENAME,
    StaQorSummary,
    StaSignoffMatrix,
    parse_sta_qor_summary,
    read_signoff_sta_matrix,
)
from chipcompiler.utility import json_read
from chipcompiler.utility.path import path_is_within

_CHECKER_METRICS = {
    StepEnum.DRC.value: ("drc_count",),
    StepEnum.ANTENNA_CHECK.value: (
        "antenna_violation_count",
        "antenna_signal_net_count",
        "antenna_gate_pin_count",
    ),
    StepEnum.EMIR.value: ("emir_ir_drop_ratio", "emir_em_violation_count"),
    StepEnum.POWER_ANALYSIS.value: ("power_analysis_dynamic_uw", "power_analysis_leakage_uw"),
    StepEnum.LVS.value: ("lvs_count",),
    StepEnum.STA.value: ("sta_setup_violation_count", "sta_hold_violation_count"),
}
_MODES = ("setup", "hold")
_SLACK_IDS = tuple(f"sta_{mode}_{metric}" for mode in _MODES for metric in ("wns", "tns"))


def _checker_values(payload: dict, metric_ids: tuple[str, ...]) -> dict[str, int | float] | None:
    """Absent counts remain unavailable; a present but invalid measurement is not evidence."""
    integrity = payload.get("integrity", {})
    if not isinstance(integrity, dict):
        return None
    invalid = integrity.get("invalid_metric_source_ids", [])
    if not isinstance(invalid, list):
        return None
    values = {}
    for key in metric_ids:
        if key in invalid:
            return None
        candidates = [
            metric
            for metric in payload["metrics"]
            if isinstance(metric, dict) and metric.get("id") == key
        ]
        if not candidates:
            continue
        if len(candidates) != 1:
            if key in _SLACK_IDS:
                return None
            continue
        metric = candidates[0]
        unit = METRIC_REGISTRY[key][0]
        value = metric.get("value")
        if (
            metric.get("unit") != unit
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not isfinite(value))
            or (value < 0 and key not in _SLACK_IDS)
            or (unit == "count" and int(value) != value)
        ):
            return None
        values[key] = value
    return values


def read_checker_evidence(
    root: Path,
    step: dict,
    design: str,
    *,
    directories: StepDirectories | None = None,
    max_bytes: int = CHECKLIST_READ_MAX_BYTES,
    include_timing: bool = False,
) -> dict:
    """Read the v3 checker contract; signoff also checks optional signed slack metrics."""
    record = {
        "availability": "not_verified",
        "verdict": "unknown",
        "has_violations": None,
        "violation_count": None,
        "counts": {},
        "source": None,
    }
    if step["name"] in ADVISORY_FLOW_STEPS:
        record["advisory"] = True
    if step["state"].lower() != "success":
        return record
    name, tool = step["name"], step["tool"]
    # Checker evidence is only read for the tool each step canonically runs.
    if name in STEP_TOOLS and tool not in LEC_STEP_TOOLS and STEP_TOOLS[name] != tool:
        record["availability"] = "unsupported_tool"
        return record
    try:
        if "directory" in step or (directories is not None and name not in directories.by_step):
            directory = recorded_step_directory(step)
        else:
            directory = (directories or StepDirectories.at(root)).name(name)
    except ValueError:
        record["availability"] = "invalid"
        return record
    step_root = root / directory
    metric_ids = _CHECKER_METRICS.get(name)
    if metric_ids is None:
        if tool in LEC_STEP_TOOLS:
            return _lec_evidence(root, step_root, name, design, record, max_bytes)
        record["availability"] = "not_applicable"
        return record
    path = step_root / "analysis" / QOR_METRICS_FILENAME
    record["source"] = str(path)
    result = read_workspace_artifact(root, path, max_bytes)
    record["availability"] = result.status
    if result.status != "available":
        return record
    payload = result.data
    if (
        payload is None
        or payload.get("schema_version") != QOR_METRICS_SCHEMA_VERSION
        or payload.get("step") != name
        or payload.get("tool") != tool
        or payload.get("status") != "success"
        or not isinstance(payload.get("metrics"), list)
    ):
        record["availability"] = "invalid"
        return record
    timing = include_timing and name == StepEnum.STA.value
    values = _checker_values(payload, metric_ids + _SLACK_IDS if timing else metric_ids)
    if values is None:
        record["availability"] = "invalid"
        return record
    if timing:
        record["measurements"] = {key: values.pop(key) for key in _SLACK_IDS if key in values}
    counts = {
        key: int(value) for key, value in values.items() if METRIC_REGISTRY[key][0] == "count"
    }
    record["counts"] = counts
    if name in {StepEnum.EMIR.value, StepEnum.POWER_ANALYSIS.value}:
        record["measurements"] = values
    if not values:
        record["availability"] = (
            "missing_measurement"
            if name in {StepEnum.EMIR.value, StepEnum.POWER_ANALYSIS.value}
            else "missing_count"
        )
        return record
    complete = len(values) == len(metric_ids)
    record["availability"] = "available" if complete else "partial"
    if name == StepEnum.POWER_ANALYSIS.value:
        record["verdict"] = "measured"
        return record
    if name == StepEnum.ANTENNA_CHECK.value:
        violations = counts.get("antenna_violation_count")
        covered = bool(
            counts.get("antenna_gate_pin_count") and counts.get("antenna_signal_net_count")
        )
        if not covered and not violations:
            record["availability"] = "not_verified"
            return record
        record["violation_count"] = violations
        violated = bool(violations)
    else:
        violated = (
            any(count > 0 for count in counts.values())
            or values.get("emir_ir_drop_ratio", 0) > 0.05
        )
    record["has_violations"] = True if violated else False if complete else None
    record["verdict"] = "violated" if violated else "clean" if complete else "unknown"
    if len(metric_ids) == 1:
        record["violation_count"] = counts[metric_ids[0]]
    return record


def _lec_evidence(
    root: Path, step_root: Path, name: str, design: str, record: dict, max_bytes: int
) -> dict:
    path = step_root / "output" / f"{design}_{name}_result.json"
    record["source"] = str(path)
    result = read_workspace_artifact(root, path, max_bytes)
    record["availability"] = result.status
    if result.status != "available" or result.data is None:
        return record
    if result.data.get("status") == "proven":
        record["verdict"] = "proven_saved"
    else:
        record["availability"] = "not_verified"
    return record


@dataclass(frozen=True, slots=True)
class QorGateVerdict:
    status: Literal["pass", "fail", "unknown"]
    reason: str
    source: str | None
    violation_count: int | None = None
    failed_items: tuple[str, ...] = ()
    provisional: bool = False
    stale: bool = False


StaTimingTruth = dict[str, QorGateVerdict]


@dataclass(frozen=True, slots=True)
class _Checker:
    name: str
    root: Path
    directory: Path
    prefix: str
    evidence: dict

    def display(self, path: Path) -> str:
        return self.prefix + path.relative_to(self.root).as_posix()

    @property
    def source(self) -> str:
        return self.display(self.directory / "analysis" / QOR_METRICS_FILENAME)


def _checker(
    workspace: Workspace, name: str, lineage: SignoffLineageContext | None
) -> _Checker | None:
    root = Path(workspace.directory)
    prefix = ""
    steps = [s for s in signoff_flow_steps(root, workspace) if s.get("name") == name]
    if not steps and lineage and (resolved := lineage.resolved_steps.get(name)):
        root = resolved.workspace_dir
        prefix = f"{resolved.workspace_id}/"
        steps = [s for s in signoff_flow_steps(root) if s.get("name") == name]
    if len(steps) != 1 or steps[0].get("state") != StateEnum.Success.value:
        return None
    step = steps[0]
    if not isinstance(step.get("tool"), str):
        return None
    try:
        directory = root / recorded_step_directory(step)
    except ValueError:
        return None
    evidence = read_checker_evidence(root, step, "", include_timing=True)
    if evidence["availability"] == "missing":
        path = Path(evidence["source"])
        if path.is_symlink() or path.exists():  # Not an absent legacy artifact.
            evidence["availability"] = "invalid"
    return _Checker(name, root, directory, prefix, evidence)


@dataclass(frozen=True, slots=True)
class _Corner:
    state: Literal["valid_complete", "valid_setup_only", "empty_placeholder", "invalid_or_missing"]
    source: str
    summary: StaQorSummary | None = None

    def timing(self, mode: str) -> tuple[int, float, float]:
        """Called only after checking coverage for the requested mode."""
        s = self.summary
        assert s is not None
        if mode == "setup":
            return s.setup_nvp, s.setup_wns, s.setup_tns
        assert s.hold_nvp is not None and s.hold_wns is not None and s.hold_tns is not None
        return s.hold_nvp, s.hold_wns, s.hold_tns


def _corner(checker: _Checker, name: str, path: Path) -> _Corner:
    source = checker.display(path)
    try:
        data = json_read(path) if path_is_within(path, checker.root) else {}
    except (OSError, RuntimeError):
        data = {}
    if data == {"path_groups": [], "summary": {"setup": {}, "hold": {}}}:
        return _Corner("empty_placeholder", source)
    if summary := parse_sta_qor_summary(name, path, data, require_hold=True):
        return _Corner("valid_complete", source, summary)
    if summary := parse_sta_qor_summary(name, path, data, require_hold=False):
        return _Corner("valid_setup_only", source, summary)
    return _Corner("invalid_or_missing", source)


def _closure_failures(checker: _Checker) -> dict[str, QorGateVerdict]:
    """A count cannot certify coverage or reverse a failed full closure gate."""
    reason = f"{checker.name}_violations"
    failures = {}
    summary = checker.directory / "analysis" / QOR_SUMMARY_FILENAME
    for gate in summary_gates(json_read(summary)):
        gate_id = gate.get("id")
        if isinstance(gate_id, str) and gate.get("state") in ("failed", "unavailable"):
            source = checker.display(summary)
            detail = f"{source}: {gate_id} {gate['state']}: {gate_reason(gate)}"
            failures[gate_id] = QorGateVerdict("fail", reason, source, failed_items=(detail,))
    # Physical checker snapshots are already present in the checklist being overlaid.
    if checker.name != StepEnum.STA.value:
        return failures
    path = checker.directory / CHECKLIST_FILENAME
    snapshot = json_read(path)
    if (
        snapshot.get("schema_version") == CHECKLIST_SCHEMA_VERSION
        and snapshot.get("kind") == "signoff_checklist"
    ):
        for item in snapshot.get("checklist", []):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            if item.get("blocked") is True or item.get("state") == "failed":
                source = checker.display(path)
                detail = f"{source}: {item['id']}: {item.get('summary') or item.get('state')}"
                gate_id = item["id"].replace("quality.", "qor.", 1)
                failures.setdefault(
                    gate_id,
                    QorGateVerdict("fail", reason, source, failed_items=(detail,)),
                )
    return failures


def _timing_gate(checker: _Checker, mode: str, corners: list[_Corner]) -> QorGateVerdict:
    evidence = checker.evidence
    availability = evidence["availability"]
    source = checker.source
    metric_id = f"sta_{mode}_violation_count"
    count = evidence["counts"].get(metric_id)
    incomplete = [
        f"{corner.source}: hold or frequency incomplete"
        for corner in corners
        if mode == "hold" and corner.state == "valid_setup_only"
    ]
    if incomplete:
        return QorGateVerdict("fail", "sta_evidence_conflict", source, count, tuple(incomplete))
    if availability not in ("available", "missing"):
        return QorGateVerdict(
            "fail",
            "sta_evidence_unavailable",
            source,
            count,
            (f"{source}: {availability}",),
            provisional=True,
            stale=availability in ("corrupt", "invalid"),
        )
    if not corners and count is None:
        return QorGateVerdict(
            "unknown", "sta_evidence_unavailable", source, provisional=True, stale=True
        )

    violations = []
    if corners:
        corner_nvp = 0
        worst_wns = worst_tns = float("inf")
        for corner in corners:
            nvp, wns, tns = corner.timing(mode)
            corner_nvp += nvp
            worst_wns = min(worst_wns, wns)
            worst_tns = min(worst_tns, tns)
            if nvp or wns < 0 or tns < 0:
                violations.append(f"{corner.source}: {mode} nvp={nvp}, wns={wns}, tns={tns}")
        if count is not None and count != corner_nvp:
            paths = ", ".join(c.source for c in corners)
            conflict = (
                f"{source}: {metric_id}={count} conflicts with "
                f"{paths}: {mode} corner_nvp={corner_nvp}"
            )
            return QorGateVerdict(
                "fail", "sta_evidence_conflict", source, count, (conflict, *violations)
            )
        if count is None:
            source = corners[0].source
            count = corner_nvp
        if corner_nvp or worst_wns < 0 or worst_tns < 0:
            violations.append(
                f"{mode} corner_nvp={corner_nvp}, worst_wns={worst_wns}, worst_tns={worst_tns}"
            )
    elif count:
        violations.append(f"{source}: {metric_id}={count}")
    for key, value in evidence.get("measurements", {}).items():
        if key.startswith(f"sta_{mode}_") and value < 0:
            violations.append(f"{source}: {key}={value}")
    if violations:
        return QorGateVerdict("fail", "sta_violations", source, count, tuple(violations))
    return QorGateVerdict("pass", "sta_clean", source, count)


def evaluate_sta_timing_truth(
    workspace: Workspace,
    *,
    lineage: SignoffLineageContext | None = None,
    matrix: StaSignoffMatrix | None = None,
) -> StaTimingTruth:
    """Evaluate both modes against one snapshot of the exporting workspace's matrix."""
    matrix = matrix or read_signoff_sta_matrix(Path(workspace.directory) / STA_CONFIG_PATH)
    if matrix.error:
        conflict = QorGateVerdict(
            "fail", "sta_evidence_conflict", STA_CONFIG_PATH, failed_items=(matrix.error,)
        )
        return dict.fromkeys(_MODES, conflict)
    checker = _checker(workspace, StepEnum.STA.value, lineage)
    if checker is None:
        unknown = QorGateVerdict("unknown", "sta_evidence_unavailable", None, provisional=True)
        return dict.fromkeys(_MODES, unknown)
    corners = [
        _corner(checker, name, directory / STA_QOR_SUMMARY_FILENAME)
        for name, directory in matrix.directories(checker.directory / "feature")
    ]
    if all(c.state == "empty_placeholder" for c in corners):
        corners = []
    problems = tuple(f"{c.source}: {c.state}" for c in corners if c.summary is None)
    if problems:
        conflict = QorGateVerdict(
            "fail", "sta_evidence_conflict", checker.source, failed_items=problems
        )
        return dict.fromkeys(_MODES, conflict)
    failures = _closure_failures(checker)
    result = {}
    for mode in _MODES:
        verdict = _timing_gate(checker, mode, corners)
        if verdict.status == "pass":
            verdict = failures.get(f"qor.sta.{mode}_closed", verdict)
        result[mode] = verdict
    return result


def evaluate_physical_checker_truth(
    workspace: Workspace, name: str, *, lineage: SignoffLineageContext | None = None
) -> QorGateVerdict:
    """Zero DRC/LVS count cannot overrule an explicit closure failure."""
    checker = _checker(workspace, name, lineage)
    unavailable = f"{name}_evidence_unavailable"
    if checker is None:
        return QorGateVerdict("unknown", unavailable, None, provisional=True)
    availability = checker.evidence["availability"]
    count = checker.evidence["violation_count"]
    if failure := _closure_failures(checker).get(f"qor.{name}.clean"):
        return QorGateVerdict("fail", failure.reason, failure.source, count, failure.failed_items)
    if availability == "missing":
        return QorGateVerdict("unknown", unavailable, checker.source, provisional=True, stale=True)
    if availability != "available" or count:
        detail = f"{name}_count={count}" if availability == "available" else availability
        return QorGateVerdict(
            "fail",
            f"{name}_violations" if count else unavailable,
            checker.source,
            count,
            (f"{checker.source}: {detail}",),
            provisional=availability != "available",
            stale=availability in ("corrupt", "invalid"),
        )
    return QorGateVerdict("pass", f"{name}_clean", checker.source, count)


@dataclass(frozen=True, slots=True)
class SignoffQorTruth:
    matrix: StaSignoffMatrix
    gates: dict[str, QorGateVerdict]


def evaluate_signoff_qor(
    workspace: Workspace, *, lineage: SignoffLineageContext | None = None
) -> SignoffQorTruth:
    """Share a single evidence snapshot between CLI gates, checklist and packaging."""
    matrix = read_signoff_sta_matrix(Path(workspace.directory) / STA_CONFIG_PATH)
    sta = evaluate_sta_timing_truth(workspace, lineage=lineage, matrix=matrix)
    gates = {f"sta.{mode}_closed": verdict for mode, verdict in sta.items()}
    for name in (StepEnum.DRC.value, StepEnum.LVS.value):
        gates[f"{name}.clean"] = evaluate_physical_checker_truth(workspace, name, lineage=lineage)
    return SignoffQorTruth(matrix, gates)


def live_qor_checklist_items(truth: SignoffQorTruth, existing_items: list[dict]) -> list[dict]:
    """Emit only blocking overrides; never promote a saved failure on zero NVP."""
    existing = {item.get("id"): item for item in existing_items}
    items = []
    for key, verdict in truth.gates.items():
        if verdict.status != "fail":
            continue
        item_id = f"quality.{key}"
        prior = existing.get(item_id, {})
        source = {
            **prior.get("source", {}),
            "kind": "qor_gate",
            "path": verdict.source,
            "gate_id": f"qor.{key}",
        }
        items.append(
            ChecklistItem(
                id=item_id,
                step=key.split(".")[0],
                category="quality_gate",
                owner=CheckOwner.QOR,
                policy=CheckPolicy.BLOCK,
                state=CheckState.FAILED,
                title=prior.get("title") or item_id,
                summary="; ".join(verdict.failed_items),
                source=source,
                evidence=[{"kind": "file", "path": verdict.source}],
            ).to_record()
        )
    return items
