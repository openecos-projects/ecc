"""Live, read-only signoff evidence shared by gates and package collection."""

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.analysis.qor.metric_registry import METRIC_REGISTRY
from chipcompiler.analysis.qor.summary_contract import summary_gates
from chipcompiler.data import ADVISORY_FLOW_STEPS, LEC_STEP_TOOLS, POST_HARDEN_GDS_STEPS, Workspace
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.handshake.stale import stale_steps
from chipcompiler.data.step import (
    STEP_DIRECTORIES,
    STEP_TOOLS,
    StepDirectories,
    recorded_step_directory,
)
from chipcompiler.engine.snapshot.limits import CHECKLIST_READ_MAX_BYTES, read_workspace_artifact
from chipcompiler.tools.ecc import sta_qor
from chipcompiler.tools.ecc.builder import QOR_SUMMARY_FILENAME
from chipcompiler.utility import json_read
from chipcompiler.utility.json import finite_number
from chipcompiler.utility.path import resolve_relative_child

from .lineage import SignoffLineageContext, _flow_steps, resolve_step_dir
from .models import CHECKER_METRICS, CLOSURE_GATES, FinalGdsResult, WorkspaceFreshness

_FlowRows = Sequence[Mapping[str, Any]]
_INCOMPLETE = "timing_models_incomplete"


def checker_evidence(
    root: Path,
    step: Mapping[str, Any],
    design: str,
    *,
    directories: StepDirectories | None = None,
    max_bytes: int = CHECKLIST_READ_MAX_BYTES,
) -> dict:
    name, tool = step["name"], step.get("tool")
    record: dict = dict(availability="not_verified", verdict="unknown", source=None)
    record.update(has_violations=None, violation_count=None, counts={})
    if name in ADVISORY_FLOW_STEPS:
        record["advisory"] = True
    if not isinstance(tool, str) or str(step.get("state")).lower() != "success":
        return record
    if name in STEP_TOOLS and tool not in LEC_STEP_TOOLS and STEP_TOOLS[name] != tool:
        return record | {"availability": "unsupported_tool"}
    try:
        if "directory" in step or (directories and name not in directories.by_step):
            directory = recorded_step_directory(step)
        else:
            directory = (directories or StepDirectories.at(root)).name(name)
    except ValueError:
        return record | {"availability": "invalid"}
    ids = CHECKER_METRICS.get(name)
    if not ids and tool not in LEC_STEP_TOOLS:
        return record | {"availability": "not_applicable"}
    file = "analysis/qor_metrics.json" if ids else f"output/{design}_{name}_result.json"
    path = root / directory / file
    result = read_workspace_artifact(root, path, max_bytes)
    record.update(source=str(path), availability=result.status)
    data = result.data
    if data is None:
        return record
    if not ids:
        if data.get("status") != "proven":
            return record | {"availability": "not_verified"}
        return record | {"verdict": "proven_saved"}

    meta = data.get("integrity", {})
    invalid = meta.get("invalid_metric_source_ids", []) if isinstance(meta, dict) else None
    metrics = data.get("metrics")
    expected = dict(schema_version=3, step=name, tool=tool, status="success")
    if not isinstance(metrics, list) or any(data.get(k) != v for k, v in expected.items()):
        return record | {"availability": "invalid"}
    if not isinstance(invalid, list) or any(key in invalid for key in ids):
        return record | {"availability": "invalid"}
    values, counts = {}, {}
    for key in ids:
        matches = [m for m in metrics if isinstance(m, dict) and m.get("id") == key]
        if len(matches) != 1:
            continue
        value = finite_number(matches[0].get("value"))
        unit = METRIC_REGISTRY[key][0]
        if value is None or value < 0 or matches[0].get("unit") != unit:
            return record | {"availability": "invalid"}
        if unit == "count":
            if int(value) != value:
                return record | {"availability": "invalid"}
            counts[key] = int(value)
        values[key] = value
    record["counts"] = counts
    if name in {"emir", "power_analysis"}:
        record["measurements"] = values
    if not values:
        missing = "missing_measurement" if "measurements" in record else "missing_count"
        return record | {"availability": missing}
    complete = len(values) == len(ids)
    record["availability"] = "available" if complete else "partial"
    if name == "power_analysis":
        return record | {"verdict": "measured"}
    if name == "antenna_check":
        violations = counts.get("antenna_violation_count")
        if not violations and not all(counts.get(key) for key in ids[1:]):
            return record | {"availability": "not_verified"}
        record["violation_count"] = violations
        violated = bool(violations)
    else:
        # emir_ir_drop_ratio is the worst-case aggregate of VDD IR drop and VSS
        # ground bounce (max of the two). Rail-specific values are available in
        # EmirFacts (vdd_worst_drop_pct, vss_worst_bounce_pct).
        violated = any(counts.values()) or values.get("emir_ir_drop_ratio", 0) > 0.05
        if len(ids) == 1:
            record["violation_count"] = counts[ids[0]]
    record["has_violations"] = violated if complete or violated else None
    record["verdict"] = "violated" if violated else "clean" if complete else "unknown"
    return record


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def resolve_final_gds(
    dirs: StepDirectories, flow_steps: _FlowRows, design: str, lineage: SignoffLineageContext
) -> FinalGdsResult:
    states = {name: step.state for name, step in lineage.resolved_steps.items()}
    states.update({s["name"]: s["state"] for s in flow_steps})
    enabled = (s for s in reversed(POST_HARDEN_GDS_STEPS) if states.get(s, "Skipped") != "Skipped")
    name = next(enabled, "filler")
    local = set(dirs.by_step)
    step, owner, inherited = resolve_step_dir(dirs.root, dirs, lineage, name, local_steps=local)
    path = step / "output" / f"{design}_{name}.gds"
    metadata_valid = True
    if name in POST_HARDEN_GDS_STEPS:
        summary = step / "feature" / f"{name}.step.json"
        if summary.is_file():
            payload = json_read(summary)
            candidate = resolve_relative_child(step, step / "output", payload.get("output_gds"))
            metadata_valid = bool(payload) and (
                "output_gds" not in payload
                or payload["output_gds"] is None
                or candidate is not None
            )
            if candidate is not None:
                path = candidate
    if name not in states:
        status, reason = "unknown", "final_gds_unavailable"
    elif states[name] != "Success":
        status, reason = "fail", f"final_gds_{name}_incomplete"
    elif not metadata_valid:
        status, reason = "fail", "final_gds_metadata_invalid"
    elif not _nonempty(path):
        status, reason = "fail", "final_gds_missing"
    else:
        status, reason = "pass", "artifact_available"
    return FinalGdsResult(name, path, step.parent, owner, inherited, status, reason)


def _corners(config: Path, root: Path) -> list[tuple[str, Path]]:
    workspace = Workspace(directory=config.parent.parent, config={"sta": config})
    return sta_qor.configured_sta_artifact_directories(workspace, root)


def reconcile_checker_qor(root: Path, step: Mapping[str, Any]) -> dict[str, dict]:
    """Overlay closure evidence on live summary gates; a violation wins over any clean source."""
    name = step["name"]
    evidence = checker_evidence(root, step, "")
    if not evidence["source"]:
        return {}
    metrics = Path(evidence["source"])
    summary = metrics.with_name(QOR_SUMMARY_FILENAME)
    data = read_workspace_artifact(root, summary, CHECKLIST_READ_MAX_BYTES).data
    gates = {g["id"]: g for g in summary_gates(data) if isinstance(g.get("id"), str)}
    feature = metrics.parent.parent / "feature"
    corners = _corners(root / "config/sta_ecc.json", feature) if name == "sta" else []
    reports = [
        sta_qor.read_sta_qor_summary(c, p / sta_qor.STA_QOR_SUMMARY_FILENAME, require_hold=False)
        for c, p in corners
    ]
    for key in CHECKER_METRICS[name]:
        gate = gates.setdefault(CLOSURE_GATES[key], {})
        count = evidence["counts"].get(key)
        source = summary if count is None and gate else metrics
        incomplete = None in reports
        violated = bool(count)
        for item in reports:
            if item is None or violated:
                continue
            nvp, wns = item.setup_nvp, item.setup_wns
            if key == "sta_hold_violation_count":
                nvp, wns = item.hold_nvp, item.hold_wns
                incomplete |= nvp is None or wns is None or item.hold_tns is None
            if nvp or (wns is not None and wns < 0):
                violated, source, count = True, item.path, nvp
        if violated:
            state, reason = "failed", f"{name}_violations"
        elif gate.get("state") == "failed":
            state, reason, source = "failed", f"{name}_closure_failed", summary
        elif incomplete:
            state, reason = "unavailable", "sta_corner_incomplete"
        elif count == 0 or (evidence["availability"] == "missing" and gate.get("state") == "pass"):
            state, reason = "pass", f"{name}_clean"
        else:
            state, reason = "unavailable", f"{name}_evidence_unavailable"
        gate.update(state=state, reason=reason, source=str(source), violation_count=count)
        gate["availability"] = evidence["availability"]
    return gates


def _directory_names(steps: _FlowRows) -> dict[str, str]:
    names = {}
    for step in steps:
        name = step["name"]
        if "directory" not in step:  # Legacy ledgers used unindexed base names.
            step = {"directory": STEP_DIRECTORIES.get(name)}
        try:
            names[recorded_step_directory(step)] = name
        except ValueError:
            continue
    return names


def evaluate_workspace_freshness(
    workspace_dir: Path,
    flow_steps: _FlowRows,
    *,
    target_steps: Collection[str] | None = None,
    lineage: SignoffLineageContext | None = None,
) -> WorkspaceFreshness:
    workspace_dir = workspace_dir.resolve()
    groups: dict[Path, dict[str, str]] = {}
    if lineage:
        for name, step in lineage.resolved_steps.items():
            # Locally retained upstream directories in a bounded fork had their
            # own predecessors pruned; their handoff is verified by lineage.
            if step.workspace_dir == workspace_dir:
                continue
            groups.setdefault(step.workspace_dir, {})[step.step_dir.name] = name
    groups[workspace_dir] = _directory_names(flow_steps)
    stale, earliest = [], None
    for root, used in groups.items():
        names = used if root == workspace_dir else _directory_names(_flow_steps(root))
        findings = stale_steps(root, list(names))
        targets = set(used.values())
        if target_steps is not None:
            targets.intersection_update(target_steps)
        selected = [s for s in findings if s.step in targets]
        needed = {s.step_directory for s in selected}
        if not needed:
            continue
        stale.extend(s.step for s in selected)
        changed = set()
        for step in reversed(findings):
            if step.step_directory in needed:
                needed.update(step.stale_upstream)
                changed.update(link.step_directory for link in step.changed_inputs)
        earliest = earliest or next((names[d] for d in names if d in changed), None)
    return WorkspaceFreshness(tuple(stale), earliest or next(iter(stale), None))


def check_harden_timing_models(
    harden_dir: Path, sta_config_path: Path | None = None, *, design: str, top_module: str = ""
) -> str:
    catalog = harden_dir / "output/timing_models"
    if catalog.is_symlink():
        return _INCOMPLETE
    if not catalog.is_dir():
        items = json_read(harden_dir / CHECKLIST_FILENAME).get("checklist", [])
        recorded = {i.get("id") for i in items if isinstance(i, dict)}
        if "artifact.harden.timing_models" not in recorded:
            default = harden_dir / "output" / f"{design}_harden.lib"
            return "legacy_default_only" if _nonempty(default) else _INCOMPLETE
    manifest = json_read(catalog / "manifest.json")
    models = manifest.get("models")
    if manifest.get("schema_version") != 2 or not isinstance(models, list) or not models:
        return _INCOMPLETE
    model_stem = top_module or design
    if not model_stem:
        return _INCOMPLETE
    catalog_root = catalog.resolve()
    seen_files: set[tuple[int, int]] = set()
    covered = set()
    for model in models:
        if not isinstance(model, dict):
            return _INCOMPLETE
        corner, rc = model.get("corner"), model.get("rc_corner")
        if not isinstance(corner, str) or not isinstance(rc, str) or "temperature" not in model:
            return _INCOMPLETE
        scenario_dir = sta_qor.sta_artifact_directory(catalog, corner, model["temperature"], rc)
        if scenario_dir is None:
            return _INCOMPLETE
        expected_dir = catalog_root / scenario_dir.relative_to(catalog)
        if (
            scenario_dir.is_symlink()
            or scenario_dir.parent.is_symlink()
            or scenario_dir.resolve() != expected_dir
        ):
            return _INCOMPLETE
        for key, filename in (
            ("path", f"{model_stem}.lib"),
            ("min_path", f"{model_stem}_min.lib"),
        ):
            candidate = resolve_relative_child(catalog, scenario_dir, model.get(key))
            if candidate is None or candidate != expected_dir / filename:
                return _INCOMPLETE
            if (scenario_dir / filename).is_symlink() or not candidate.is_file():
                return _INCOMPLETE
            st = candidate.stat()
            identity = (st.st_dev, st.st_ino)
            if st.st_size <= 0 or identity in seen_files:
                return _INCOMPLETE
            seen_files.add(identity)
        covered.add(scenario_dir)
    expected = _corners(sta_config_path, catalog) if sta_config_path else []
    return "complete" if all(path in covered for _, path in expected) else _INCOMPLETE
