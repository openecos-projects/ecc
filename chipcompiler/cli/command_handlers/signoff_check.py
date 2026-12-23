import json
from contextlib import suppress
from dataclasses import asdict
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from chipcompiler.cli.core.exit_codes import EXIT_GATE_FAILED, EXIT_GATE_UNKNOWN
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.artifact_evidence import inspect_artifact
from chipcompiler.cli.inspection.discovery import (
    resolve_loaded_workspace,
    workspace_display,
)
from chipcompiler.cli.inspection.evidence_summary import flow_status
from chipcompiler.cli.inspection.project_checkers import checker_evidence
from chipcompiler.cli.inspection.qor_evidence import read_workspace_qor
from chipcompiler.data import CheckState, SkippableStepEnum, StepEnum
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step import StepDirectories, recorded_step_directory
from chipcompiler.utility import JsonObject

if TYPE_CHECKING:
    from chipcompiler.engine.signoff.final_gds import FinalGdsVerdict
    from chipcompiler.engine.signoff.freshness import SignoffFreshnessVerdict
    from chipcompiler.engine.signoff.lineage import SignoffLineageContext
    from chipcompiler.engine.signoff.qor_truth import QorGateVerdict

_PROFILES = {
    "rtl2gds": (
        "flow_complete",
        "qor_available",
        "checklist_ready",
        "drc_clean",
        "lvs_clean",
        "sta_setup_clean",
        "sta_hold_clean",
    ),
    "physical_signoff": (
        "flow_complete",
        "qor_available",
        "checklist_ready",
        "drc_clean",
        "lvs_clean",
        "sta_setup_clean",
        "sta_hold_clean",
        "lec_proven",
        "final_gds_available",
        "final_netlist_available",
    ),
}

_REQUIRED_GATES = {
    "rtl2gds": _PROFILES["rtl2gds"],
    "physical_signoff": (
        "flow_complete",
        "drc_clean",
        "lvs_clean",
        "sta_setup_clean",
        "sta_hold_clean",
        "lec_proven",
        "final_gds_available",
        "final_netlist_available",
    ),
}


def check(command_input, ctx: CommandContext) -> CommandResult:
    if command_input.profile not in _PROFILES:
        return CommandResult.err(
            [error_record("unknown_signoff_profile", profile=command_input.profile)]
        )
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    selected_flow: dict | None = None
    lineage = None
    final_gds = None
    freshness = None
    qor_gates = {}
    resolve_lineage = getattr(command_input, "resolve_lineage", True)
    if failure is not None:
        if (
            not ctx.manifest_error
            and getattr(failure, "recoverable_flow_error", False)
            and ctx.run_dir
            and Path(ctx.run_dir).is_dir()
        ):
            root = Path(ctx.run_dir)
            candidate_flow = _read_reconciled_flow(root)
            if _flow_gate(root, flow_data=candidate_flow)["status"] == "fail":
                selected_flow = candidate_flow
                from chipcompiler.engine.signoff.assessment import build_signoff_assessment

                review = build_signoff_assessment(
                    SimpleNamespace(directory=root, flow=SimpleNamespace(data=candidate_flow)),
                    resolve_lineage=resolve_lineage,
                )
            else:
                return failure
        else:
            return failure
    else:
        assert workspace is not None
        root = Path(workspace.directory)
        raw_flow = getattr(getattr(workspace, "flow", None), "data", None)
        selected_flow = raw_flow if isinstance(raw_flow, dict) else _read_reconciled_flow(root)
        from chipcompiler.engine.signoff.export import inspect_resolved_signoff
        from chipcompiler.engine.signoff.final_gds import evaluate_final_gds
        from chipcompiler.engine.signoff.freshness import evaluate_signoff_freshness
        from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
        from chipcompiler.engine.signoff.qor_truth import evaluate_signoff_qor

        lineage = resolve_signoff_lineage(workspace, resolve_lineage=resolve_lineage)
        steps = selected_flow.get("steps", [])
        freshness = evaluate_signoff_freshness(
            root,
            steps,
            lineage=lineage,
            declared_spef=getattr(getattr(workspace, "pdk", None), "spef", None),
        )
        final_gds = evaluate_final_gds(
            root,
            flow_steps=steps,
            design=getattr(getattr(workspace, "design", None), "name", "")
            or selected_flow.get("design", ""),
            lineage=lineage,
        )
        qor_truth = evaluate_signoff_qor(workspace, lineage=lineage)
        qor_gates = qor_truth.gates
        review = inspect_resolved_signoff(workspace, lineage, final_gds, freshness, qor_truth)

    metric_gate = partial(
        _metric_checker_gate, root, flow_data=selected_flow, lineage=lineage, freshness=freshness
    )
    gates = {
        "flow_complete": _flow_gate(
            root, flow_data=selected_flow, freshness=freshness, lineage=lineage
        ),
        "qor_available": _qor_gate(root),
        "checklist_ready": _checklist_gate(review),
        "drc_clean": metric_gate("drc", verdict=qor_gates.get("drc.clean")),
        "lvs_clean": metric_gate("lvs", verdict=qor_gates.get("lvs.clean")),
        **{
            f"sta_{mode}_clean": metric_gate(
                "sta", f"sta_{mode}_violation_count", verdict=qor_gates.get(f"sta.{mode}_closed")
            )
            for mode in ("setup", "hold")
        },
        "lec_proven": _lec_gate(
            root, flow_data=selected_flow, lineage=lineage, freshness=freshness
        ),
        "final_gds_available": _final_gds_gate(final_gds, freshness),
        "final_netlist_available": _netlist_artifact_gate(
            root, flow_data=selected_flow, lineage=lineage, freshness=freshness
        ),
    }
    status = _overall(gates, _REQUIRED_GATES[command_input.profile])
    records = [
        {
            "signoff": "check",
            "profile": command_input.profile,
            "workspace": workspace_display(command_input, ctx),
            "status": status,
        }
    ]
    records.extend(
        {
            "gate": name,
            "required": name in _REQUIRED_GATES[command_input.profile],
            **_contract_gate(gate),
        }
        for name in _PROFILES[command_input.profile]
        for gate in [gates[name]]
    )
    exit_code = {
        "pass": 0,
        "fail": EXIT_GATE_FAILED,
        "unknown": EXIT_GATE_UNKNOWN,
    }[status]
    return CommandResult(records=tuple(records), exit_code=exit_code)


def _contract_gate(gate: dict) -> dict:
    """Return the stable gate contract shared by CLI and GUI consumers."""
    result = {
        "status": gate.get("status", "unknown"),
        "reason": gate.get("reason"),
        "source": gate.get("source"),
        "failed_items": gate.get("failed_items", []),
        "violation_count": gate.get("violation_count"),
        "stale": bool(gate.get("stale", False)),
        "provisional": bool(gate.get("provisional", False)),
    }
    for key in ("bytes", "sha256", "source_step", "attempt_id"):
        if gate.get(key) is not None:
            result[key] = gate[key]
    return result


def _stale_gate(
    freshness: "SignoffFreshnessVerdict | None", reason: str, *steps: str
) -> dict | None:
    if not freshness:
        return None
    failures = [
        finding
        for step in steps or freshness.blocking_steps
        if (finding := freshness.findings_by_step.get(step))
    ]
    if not failures:
        return None
    return {
        "status": "fail",
        "reason": reason,
        "source": failures[0].source["path"] if steps else "home/flow.json",
        "stale": True,
        "failed_items": [finding.summary for finding in failures],
    }


def _flow_gate(
    root: Path,
    *,
    flow_data: dict | None = None,
    freshness: "SignoffFreshnessVerdict | None" = None,
    lineage: "SignoffLineageContext | None" = None,
) -> dict:
    if stale := _stale_gate(freshness, "flow_stale"):
        return stale
    if lineage and lineage.has_blocking_issues:
        issues = [issue for issue in lineage.issues if issue.blocking]
        return {
            "status": "fail",
            "reason": issues[0].code,
            "source": issues[0].location,
            "failed_items": [issue.summary for issue in issues],
        }
    data = _read(root / "home" / "flow.json") if flow_data is None else flow_data
    steps = data.get("steps") if isinstance(data, dict) else None
    if not isinstance(steps, list) or not steps:
        return {"status": "unknown", "reason": "flow_unavailable", "source": "home/flow.json"}
    status = flow_status(data)
    if status in {"passed", "success"}:
        return {"status": "pass", "reason": "flow_state", "source": "home/flow.json"}
    if status in {"failed", "blocked", "ongoing", "running", "unstart", "not_started", "partial"}:
        return {"status": "fail", "reason": "flow_not_complete", "source": "home/flow.json"}
    return {"status": "unknown", "reason": "flow_state", "source": "home/flow.json"}


def _qor_gate(root: Path) -> dict:
    evidence = read_workspace_qor(root, allow_legacy=True)
    if evidence["score"] is not None:
        return {"status": "pass", "reason": "qor_available", "source": "home/qor_report.json"}
    return {
        "status": "unknown",
        "reason": "qor_unavailable",
        "source": "home/qor_report.json",
        "stale": evidence["availability"] == "stale",
    }


def _checklist_gate(review: dict) -> dict:
    status = review.get("status")
    source = f"home/{CHECKLIST_FILENAME}"
    if status == "ready":
        return {"status": "pass", "reason": "checklist_ready", "source": source}
    if status == "blocked":
        return {"status": "fail", "reason": "checklist_blocked", "source": source}
    return {"status": "unknown", "reason": "checklist_attention", "source": source}


def _read_reconciled_flow(root: Path) -> dict:
    from chipcompiler.data.flow.document import load_flow_document
    from chipcompiler.data.schema_versions import UnsupportedSchemaVersionError

    try:
        return dict(load_flow_document(root / "home" / "flow.json", validate_records=False))
    except UnsupportedSchemaVersionError:
        return {}


def _step_directories(root: Path, *, flow_data: dict | None = None) -> StepDirectories:
    if flow_data is None:
        try:
            return StepDirectories.at(root)
        except ValueError:
            flow_data = _read(root / "home" / "flow.json")
    from chipcompiler.engine.signoff.freshness import valid_step_records

    steps = flow_data.get("steps", []) if isinstance(flow_data, dict) else []
    return StepDirectories.from_records(
        root, valid_step_records(steps) if isinstance(steps, list) else ()
    )


def _checker_gate(root: Path, checker: str) -> dict:
    step_directory = _step_directories(root).name(checker)
    source_path = root / step_directory / CHECKLIST_FILENAME
    data = _read(source_path)
    if not data:
        source_path = root / "home" / CHECKLIST_FILENAME
        data = _read(source_path)
    items = data.get("checklist", []) if isinstance(data, dict) else []
    matching = [
        item
        for item in items
        if isinstance(item, dict)
        and (
            str(item.get("category", "")).lower() == checker
            or str(item.get("step", "")).lower() == checker
            or (
                source_path.parent.name == step_directory
                and item.get("category") in {"quality_gate", "artifact", "report"}
            )
        )
    ]
    if not matching:
        return {
            "status": "unknown",
            "reason": f"{checker}_evidence_unavailable",
            "source": str(source_path.relative_to(root)),
            "violation_count": None,
            "failed_items": [],
        }
    failed_items = [
        item.get("title", "")
        for item in matching
        if item.get("state") == CheckState.FAILED or item.get("blocked") is True
    ]
    if any(
        item.get("state") == CheckState.FAILED or item.get("blocked") is True for item in matching
    ):
        return {
            "status": "fail",
            "reason": f"{checker}_violations",
            "source": str(source_path.relative_to(root)),
            "violation_count": None,
            "failed_items": failed_items,
        }
    quality_gates = [item for item in matching if item.get("category") == "quality_gate"]
    if quality_gates and all(item.get("state") == "pass" for item in quality_gates):
        return {
            "status": "pass",
            "reason": f"{checker}_clean",
            "source": str(source_path.relative_to(root)),
            "violation_count": None,
            "failed_items": [],
        }
    return {
        "status": "unknown",
        "reason": f"{checker}_incomplete",
        "source": str(source_path.relative_to(root)),
        "violation_count": None,
        "failed_items": failed_items,
    }


def _matching_steps(flow: dict, name: str) -> list[dict]:
    steps = flow.get("steps") if isinstance(flow, dict) else None
    if not isinstance(steps, list):
        return []
    return [
        row
        for row in steps
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row["name"].lower() == name
    ]


def _metric_checker_gate(
    root: Path,
    checker: str,
    metric_id: str | None = None,
    *,
    flow_data: dict | None = None,
    lineage=None,
    freshness: "SignoffFreshnessVerdict | None" = None,
    verdict: "QorGateVerdict | None" = None,
) -> dict:
    """Build a signoff gate from the canonical checker metric evidence."""
    if stale := _stale_gate(freshness, f"{checker}_stale", checker):
        return stale
    if verdict is not None:
        return {**asdict(verdict), "failed_items": list(verdict.failed_items)}
    flow = _read(root / "home" / "flow.json") if flow_data is None else flow_data
    matching = _matching_steps(flow, checker)
    if not matching and lineage is not None:
        resolved = getattr(lineage, "resolved_steps", {}).get(checker)
        if resolved is not None:
            ancestor_flow = _read_reconciled_flow(resolved.workspace_dir)
            result = _metric_checker_gate(
                resolved.workspace_dir, checker, metric_id, flow_data=ancestor_flow
            )
            if result.get("source"):
                result["source"] = f"{resolved.workspace_id}/{result['source']}"
            return result
    # Old files cannot certify a missing, duplicated or malformed step.
    step = matching[0] if len(matching) == 1 else {}
    evidence = {}
    if isinstance(step.get("state"), str) and isinstance(step.get("tool"), str):
        with suppress(KeyError, ValueError):
            evidence = checker_evidence(root, step, str(flow.get("design", "design")))
    counts = evidence.get("counts", {})
    selected = counts.get(metric_id) if metric_id else evidence.get("violation_count")
    source = evidence.get("source")
    base = {
        "source": source,
        "violation_count": selected,
        "failed_items": [],
        "stale": evidence.get("availability") in {"missing", "corrupt", "invalid"},
        "provisional": evidence.get("availability") != "available",
    }
    if evidence.get("availability") in {"available", "partial"} and selected is not None:
        base.update(
            status="pass" if selected == 0 else "fail",
            reason=f"{checker}_clean" if selected == 0 else f"{checker}_violations",
        )
        if selected:
            base["failed_items"] = [f"{metric_id or checker}={selected}"]
        return base
    base.update(status="unknown", reason=f"{checker}_evidence_unavailable")
    return base


def _sta_gate(root: Path, analysis: str) -> dict:
    result = _checker_gate(root, "sta")
    if result["status"] == "unknown":
        return result
    step_dir = _step_directories(root).name(StepEnum.STA.value)
    data = _read(root / step_dir / CHECKLIST_FILENAME)
    items = data.get("checklist", []) if isinstance(data, dict) else []
    matching = [
        item
        for item in items
        if isinstance(item, dict)
        and analysis in f"{item.get('id', '')} {item.get('title', '')}".lower()
    ]
    source = f"{step_dir}/{CHECKLIST_FILENAME}"
    if not matching:
        return {
            "status": "unknown",
            "reason": f"sta_{analysis}_evidence_unavailable",
            "source": source,
            "failed_items": [],
        }
    failed_items = [
        item.get("title", "") for item in matching if item.get("state") != CheckState.PASS
    ]
    return {
        "status": "fail" if failed_items else "pass",
        "reason": f"sta_{analysis}_{'violations' if failed_items else 'clean'}",
        "source": source,
        "failed_items": failed_items,
        "violation_count": None,
    }


def _lec_gate(
    root: Path,
    *,
    flow_data: dict | None = None,
    lineage=None,
    freshness: "SignoffFreshnessVerdict | None" = None,
) -> dict:
    from chipcompiler.cli.core.output import flow_step_status

    lec_name = SkippableStepEnum.POST_ROUTE_LEC.value
    if stale := _stale_gate(freshness, "lec_stale", lec_name):
        return stale
    flow = _read(root / "home" / "flow.json") if flow_data is None else flow_data
    lec_steps = _matching_steps(flow, lec_name)
    if not lec_steps and lineage is not None:
        resolved = getattr(lineage, "resolved_steps", {}).get(lec_name)
        if resolved is not None:
            ancestor_flow = _read_reconciled_flow(resolved.workspace_dir)
            result = _lec_gate(resolved.workspace_dir, flow_data=ancestor_flow)
            if result.get("source"):
                result["source"] = f"{resolved.workspace_id}/{result['source']}"
            return result
    unavailable = {"status": "unknown", "reason": "lec_evidence_unavailable", "source": None}
    lec_step = lec_steps[0] if len(lec_steps) == 1 else {}
    lec_state = lec_step.get("state")
    if not isinstance(lec_state, str) or flow_step_status(lec_state) != "success":
        return unavailable
    try:
        lec_dir = recorded_step_directory(lec_step)
    except ValueError:
        return unavailable
    result_path = root / lec_dir / "output"
    candidates = list(result_path.glob("*_result.json")) if result_path.is_dir() else []
    if len(candidates) != 1:
        return {**unavailable, "source": str(result_path.relative_to(root))}
    data = _read(candidates[0])
    source = str(candidates[0].relative_to(root))
    if data.get("status") == "proven":
        return {"status": "pass", "reason": "lec_proven", "source": source}
    if data:
        return {"status": "fail", "reason": "lec_not_proven", "source": source}
    return {"status": "unknown", "reason": "lec_evidence_invalid", "source": source}


def _final_gds_gate(
    verdict: "FinalGdsVerdict | None", freshness: "SignoffFreshnessVerdict | None" = None
) -> dict:
    if verdict is None:  # Recovery has no trusted step ledger.
        return {"status": "unknown", "reason": "artifact_evidence_unavailable"}
    if stale := _stale_gate(freshness, "final_gds_stale", verdict.source_step):
        return {**stale, "source": verdict.display_path, "source_step": verdict.source_step}
    return {
        "status": {"available": "pass", "invalid": "fail", "missing": "unknown"}[verdict.status],
        "reason": verdict.reason,
        "source": verdict.display_path,
        "source_step": verdict.source_step,
        "attempt_id": verdict.attempt_id,
        "bytes": verdict.bytes,
        "sha256": verdict.sha256,
    }


def _artifact_gate(root: Path, label: str, checklist: str) -> dict:
    checklist_path = root / checklist
    data = _read(checklist_path)
    items = data.get("checklist", []) if isinstance(data, dict) else []
    if not isinstance(items, list):
        items = []
    item = next(
        (item for item in items if isinstance(item, dict) and item.get("title") == label),
        None,
    )
    if not isinstance(item, dict):
        return {"status": "unknown", "reason": "artifact_evidence_unavailable", "source": checklist}
    source = JsonObject(item.get("source"))
    relative = source.get("path")
    if not isinstance(relative, str) or Path(relative).is_absolute():
        return {"status": "unknown", "reason": "artifact_path_invalid", "source": checklist}
    evidence = inspect_artifact(root, relative, include_hash=True)
    if evidence["availability"] != "available" or evidence["bytes"] == 0:
        return {"status": "unknown", "reason": "artifact_unavailable", "source": relative}
    if item.get("state") != CheckState.PASS or item.get("blocked") is True:
        return {"status": "fail", "reason": "artifact_checklist_failed", "source": relative}
    return {
        "status": "pass",
        "reason": "artifact_available",
        "source": relative,
        "bytes": evidence["bytes"],
        "sha256": evidence["sha256"],
    }


def _netlist_artifact_gate(
    root: Path,
    *,
    flow_data: dict | None = None,
    lineage=None,
    freshness: "SignoffFreshnessVerdict | None" = None,
) -> dict:
    lec_name = SkippableStepEnum.POST_ROUTE_LEC.value
    if stale := _stale_gate(freshness, "artifact_stale", lec_name, StepEnum.FILLER.value):
        return stale
    directories = _step_directories(root, flow_data=flow_data)
    if lineage is not None and lec_name not in directories.by_step:
        resolved = lineage.resolved_steps.get(lec_name)
        if resolved is not None:
            ancestor_flow = _read_reconciled_flow(resolved.workspace_dir)
            result = _netlist_artifact_gate(resolved.workspace_dir, flow_data=ancestor_flow)
            if result.get("source"):
                result["source"] = f"{resolved.workspace_id}/{result['source']}"
            return result
        return {"status": "unknown", "reason": "artifact_evidence_unavailable", "source": None}
    lec_dir = directories.name(lec_name)
    result_path = root / lec_dir / "output"
    candidates = list(result_path.glob("*_result.json")) if result_path.is_dir() else []
    if len(candidates) != 1:
        return {
            "status": "unknown",
            "reason": "artifact_evidence_unavailable",
            "source": f"{lec_dir}/output",
        }
    result = _read(candidates[0])
    relative = result.get("gate_verilog")
    if not isinstance(relative, str):
        return {
            "status": "unknown",
            "reason": "artifact_path_invalid",
            "source": str(candidates[0].relative_to(root)),
        }
    evidence = inspect_artifact(root, relative, include_hash=True)
    if evidence["availability"] != "available" or evidence["bytes"] == 0:
        reason = (
            "artifact_outside_workspace"
            if evidence["availability"] == "outside_workspace"
            else "artifact_unavailable"
        )
        return {"status": "unknown", "reason": reason, "source": str(relative)}
    return {
        "status": "pass",
        "reason": "artifact_available",
        "source": evidence["path"],
        "bytes": evidence["bytes"],
        "sha256": evidence["sha256"],
    }


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _overall(gates: dict[str, dict], required: tuple[str, ...] | None = None) -> str:
    selected = [gates[name] for name in required] if required is not None else list(gates.values())
    statuses = {gate["status"] for gate in selected}
    if "fail" in statuses:
        return "fail"
    if statuses == {"pass"}:
        return "pass"
    return "unknown"
