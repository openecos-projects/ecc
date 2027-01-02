import json
from pathlib import Path
from types import SimpleNamespace

from chipcompiler.analysis.diagnostics.evidence import flow_status
from chipcompiler.analysis.diagnostics.qor import read_workspace_qor
from chipcompiler.cli.core.exit_codes import EXIT_GATE_FAILED, EXIT_GATE_UNKNOWN
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.artifact_evidence import inspect_artifact
from chipcompiler.cli.inspection.discovery import (
    resolve_loaded_workspace,
    workspace_display,
)
from chipcompiler.data.checklist import CheckState
from chipcompiler.data.flow.policy import FlowInputStepError
from chipcompiler.data.step import StepDirectories, recorded_step_directory
from chipcompiler.data.types import StepEnum
from chipcompiler.engine.signoff.lec_evidence import PostRouteLecVerdict, evaluate_post_route_lec
from chipcompiler.engine.signoff.lineage import SignoffLineageContext, resolve_signoff_lineage
from chipcompiler.engine.signoff.models import CLOSURE_GATES
from chipcompiler.engine.signoff.readiness import (
    check_harden_timing_models,
    evaluate_workspace_freshness,
    reconcile_checker_qor,
    resolve_final_gds,
)
from chipcompiler.project.records.journal import read_without_recovery
from chipcompiler.utility import JsonObject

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


@read_without_recovery()
def check(command_input, ctx: CommandContext) -> CommandResult:
    if command_input.profile not in _PROFILES:
        return CommandResult.err(
            [error_record("unknown_signoff_profile", profile=command_input.profile)]
        )
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    selected_flow: dict | None = None
    lineage = None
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
            if (
                flow_status(candidate_flow)
                in {"failed", "blocked", "ongoing", "running", "unstart", "not_started", "partial"}
                and _flow_gate(root, flow_data=candidate_flow)["status"] == "fail"
            ):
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
        if isinstance(raw_flow, dict):
            selected_flow = raw_flow
        from chipcompiler.engine.signoff.export import inspect_signoff_package

        lineage = resolve_signoff_lineage(workspace, resolve_lineage=resolve_lineage)
        try:
            review = (
                inspect_signoff_package(workspace)
                if resolve_lineage
                else inspect_signoff_package(workspace, resolve_lineage=False)
            )
        except (FlowInputStepError, ImportError, ValueError):
            review = {}

    workspace_design = getattr(workspace, "design", None)
    design = getattr(workspace_design, "name", "")
    top_module = getattr(workspace_design, "top_module", "") or design
    gates = {
        "flow_complete": _flow_gate(
            root, flow_data=selected_flow, design=design, top_module=top_module, lineage=lineage
        ),
        "qor_available": _qor_gate(root),
        "checklist_ready": _checklist_gate(review),
        "drc_clean": _metric_checker_gate(root, "drc", flow_data=selected_flow, lineage=lineage),
        "lvs_clean": _metric_checker_gate(root, "lvs", flow_data=selected_flow, lineage=lineage),
        "sta_setup_clean": _metric_checker_gate(
            root, "sta", "sta_setup_violation_count", flow_data=selected_flow, lineage=lineage
        ),
        "sta_hold_clean": _metric_checker_gate(
            root, "sta", "sta_hold_violation_count", flow_data=selected_flow, lineage=lineage
        ),
    }
    required = _REQUIRED_GATES[command_input.profile]
    if "lec_proven" in required:
        lec = evaluate_post_route_lec(
            root, workspace=workspace, flow_data=selected_flow, lineage=lineage
        )
        directories = _step_directories(root, flow_data=selected_flow)
        if lineage is None:
            gates["final_gds_available"] = {"status": "unknown", "reason": "final_gds_unavailable"}
        else:
            gds = resolve_final_gds(
                directories, (selected_flow or {}).get("steps", []), design, lineage
            )
            gate = {"status": gds.status, "reason": gds.reason}
            if gds.status == "pass":
                prefix = f"{gds.workspace_id}/" if gds.inherited else ""
                gate = _file_gate(gds.workspace_dir, gds.path, prefix)
            gates["final_gds_available"] = {**gate, "source_step": gds.source_step}
        if lec.status == "not_required" and workspace is not None and lineage is not None:
            # Skipping LEC waives the proof, not the final netlist deliverable.
            from chipcompiler.engine.signoff.discovery import filler_netlist_path

            required = tuple(name for name in required if name != "lec_proven")
            gates["lec_proven"] = {"status": "unknown", "reason": "lec_not_required"}
            filler = lineage.resolved_steps.get(StepEnum.FILLER.value)
            directory = filler.step_dir if filler else directories.path(StepEnum.FILLER.value)
            gates["final_netlist_available"] = _file_gate(
                filler.workspace_dir if filler else root,
                filler_netlist_path(directory, workspace.design.name),
                f"{filler.workspace_id}/" if filler else "",
            )
        else:
            gates["lec_proven"] = _lec_gate(lec)
            gates["final_netlist_available"] = _netlist_artifact_gate(lec)
    status = _overall(gates, required)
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
            "required": name in required,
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
    for key in ("bytes", "sha256", "source_step", "rerun_cmd"):
        if key in gate:
            result[key] = gate[key]
    return result


def _flow_gate(
    root: Path,
    *,
    flow_data: dict | None = None,
    design: str = "",
    top_module: str = "",
    lineage: SignoffLineageContext | None = None,
) -> dict:
    data = _read_reconciled_flow(root) if flow_data is None else flow_data
    steps = data.get("steps") if isinstance(data, dict) else None
    if not isinstance(steps, list) or not steps:
        return {"status": "unknown", "reason": "flow_unavailable", "source": "home/flow.json"}
    status = flow_status(data)
    if status in {"passed", "success"}:
        if lineage is not None and any(
            issue.blocking and issue.code == "inherited_layout_modified" for issue in lineage.issues
        ):
            return {
                "status": "fail",
                "reason": "inherited_layout_modified",
                "stale": True,
                "failed_items": [issue.location for issue in lineage.issues if issue.blocking],
            }
        freshness = evaluate_workspace_freshness(root, steps, lineage=lineage)
        if freshness.stale_steps:
            return {
                "status": "fail",
                "reason": "flow_stale",
                "source": "home/flow.json",
                "stale": True,
                "failed_items": list(freshness.stale_steps),
                "rerun_cmd": freshness.rerun_cmd,
            }
        harden = next((s for s in steps if s.get("name") == "harden"), None)
        if harden and harden.get("state") == "Success":
            design = design or str(data.get("design", ""))
            directory = _step_directories(root, flow_data=data).path("harden")
            timing = check_harden_timing_models(
                directory, root / "config/sta_ecc.json", design=design, top_module=top_module
            )
            if timing == "timing_models_incomplete":
                return {
                    "status": "fail",
                    "reason": timing,
                    "source": f"{directory.name}/output/timing_models",
                }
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
    if status == "ready":
        return {"status": "pass", "reason": "checklist_ready", "source": "home/checklist.json"}
    if status == "blocked":
        return {"status": "fail", "reason": "checklist_blocked", "source": "home/checklist.json"}
    return {"status": "unknown", "reason": "checklist_attention", "source": "home/checklist.json"}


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
            flow_data = _read_reconciled_flow(root)
    steps = flow_data.get("steps", []) if isinstance(flow_data, dict) else []
    usable = []
    for step in steps if isinstance(steps, list) else ():
        if not isinstance(step, dict):
            continue
        name = step.get("name")
        if not isinstance(name, str) or not name:
            continue
        try:
            recorded_step_directory(step)
        except ValueError:
            continue
        usable.append(step)
    return StepDirectories.from_records(root, usable)


def _checker_gate(root: Path, checker: str) -> dict:
    step_directory = _step_directories(root).name(checker)
    source_path = root / step_directory / "checklist.json"
    data = _read(source_path)
    if not data:
        source_path = root / "home" / "checklist.json"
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


def _metric_checker_gate(
    root: Path,
    checker: str,
    metric_id: str | None = None,
    *,
    flow_data: dict | None = None,
    lineage: SignoffLineageContext | None = None,
) -> dict:
    """Build a signoff gate from the canonical checker metric evidence."""
    flow = _read_reconciled_flow(root) if flow_data is None else flow_data
    steps = flow.get("steps", []) if isinstance(flow, dict) else []
    if not isinstance(steps, list):
        steps = []
    matching = [
        item
        for item in steps
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item["name"].lower() == checker
    ]
    resolved = lineage.resolved_steps.get(checker) if not matching and lineage else None
    if resolved:
        root = resolved.workspace_dir
        matching = [resolved.checker_record()]
    # A checker without a single unambiguous recorded step row (empty snapshot,
    # skipped, duplicated, or outside a derived range) has no valid evidence,
    # whatever a step directory still holds.
    gates = reconcile_checker_qor(root, matching[0]) if len(matching) == 1 else {}
    gate = gates.get(CLOSURE_GATES[metric_id or f"{checker}_count"], {})
    source = gate.get("source")
    if resolved and source:
        source = f"{resolved.workspace_id}/{Path(source).relative_to(root)}"
    count = gate.get("violation_count")
    status = {"pass": "pass", "failed": "fail"}.get(gate.get("state", ""), "unknown")
    return {
        "status": status,
        "reason": gate.get("reason", f"{checker}_evidence_unavailable"),
        "source": source,
        "violation_count": count,
        "failed_items": [f"{metric_id or checker}={count}"] if count else [],
        "stale": status == "unknown" and gate.get("availability") in {"missing", "invalid"},
        "provisional": status == "unknown" or gate.get("availability") == "partial",
    }


def _sta_gate(root: Path, analysis: str) -> dict:
    result = _checker_gate(root, "sta")
    if result["status"] == "unknown":
        return result
    step_dir = _step_directories(root).name(StepEnum.STA.value)
    data = _read(root / step_dir / "checklist.json")
    items = data.get("checklist", []) if isinstance(data, dict) else []
    matching = [
        item
        for item in items
        if isinstance(item, dict)
        and analysis in f"{item.get('id', '')} {item.get('title', '')}".lower()
    ]
    source = f"{step_dir}/checklist.json"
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


def _lec_gate(verdict: PostRouteLecVerdict) -> dict:
    status, reason = {
        "proven": ("pass", "lec_proven"),
        "stale": ("fail", "lec_stale"),
        "not_proven": ("fail", "lec_not_proven"),
        "invalid": ("unknown", "lec_evidence_invalid"),
    }.get(verdict.status, ("unknown", "lec_evidence_unavailable"))
    return {"status": status, "reason": reason, "source": verdict.source, "stale": verdict.stale}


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


def _netlist_artifact_gate(verdict: PostRouteLecVerdict) -> dict:
    if verdict.result_json is None:
        return {
            "status": "unknown",
            "reason": "artifact_evidence_unavailable",
            "source": verdict.source,
        }
    relative = _read(verdict.result_json).get("gate_verilog")
    if not isinstance(relative, str):
        return {"status": "unknown", "reason": "artifact_path_invalid", "source": verdict.source}
    return _file_gate(verdict.proof_root, relative, verdict.source_prefix)


def _file_gate(root: Path, path: str | Path, prefix: str) -> dict:
    evidence = inspect_artifact(root, path, include_hash=True)
    source = prefix + evidence["path"]
    if evidence["availability"] != "available" or evidence["bytes"] == 0:
        reason = (
            "artifact_outside_workspace"
            if evidence["availability"] == "outside_workspace"
            else "artifact_unavailable"
        )
        return {"status": "unknown", "reason": reason, "source": source}
    return {
        "status": "pass",
        "reason": "artifact_available",
        "source": source,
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
