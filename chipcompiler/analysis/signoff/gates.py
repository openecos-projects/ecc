"""Checklist items and QoR gate evidence shared by local and inherited steps."""

from pathlib import Path

from chipcompiler.analysis.qor.gate_catalog import QOR_STEP_GATE_IDS, step_gate_policy
from chipcompiler.analysis.qor.summary_contract import summary_gates
from chipcompiler.data.checklist import ChecklistItem, CheckOwner, CheckPolicy, CheckState
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility import json_read


def path_text(workspace: Workspace, path: Path | str | None) -> str:
    if not path:
        return ""
    value = Path(path)
    try:
        return value.relative_to(workspace.directory).as_posix()
    except ValueError:
        return str(value)


def step_directory(step: WorkspaceStep) -> Path:
    directory = getattr(step, "directory", None)
    if directory:
        return Path(directory)
    checklist_path = step.checklist.path
    if checklist_path:
        return Path(checklist_path).parent
    return Path(".")


def file_state(path: Path | str | None) -> tuple[str, str]:
    if not path:
        return "unavailable", "No current output path is configured."
    value = Path(path)
    if not value.is_file():
        return "failed", "Required file is missing."
    if value.stat().st_size <= 0:
        return "failed", "Required file is empty."
    return "pass", "Current output is present and non-empty."


def checklist_item(
    *,
    item_id: str,
    step: str,
    category: str,
    owner: str,
    policy: str,
    state: str,
    title: str,
    summary: str,
    source: dict | None = None,
    evidence: list[dict] | None = None,
) -> dict:
    return ChecklistItem(
        id=item_id,
        step=step,
        category=category,
        owner=CheckOwner(owner),
        policy=CheckPolicy(policy),
        state=CheckState(state),
        title=title,
        summary=summary,
        source=source or {},
        evidence=evidence or [],
    ).to_record()


def _prefixed_evidence(
    step_directory: str, evidence: list, step_directories: list[str]
) -> list[dict]:
    result = []
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        path = item.get("path")
        is_workspace_step_path = isinstance(path, str) and any(
            path == directory or path.startswith(directory + "/") for directory in step_directories
        )
        if (
            isinstance(path, str)
            and path
            and not is_workspace_step_path
            and not path.startswith(step_directory + "/")
        ):
            item["path"] = f"{step_directory}/{path}"
        result.append(item)
    return result


def _gate_summary(gate: dict) -> str:
    facts = []
    for metric in gate.get("metrics", []):
        if not isinstance(metric, dict):
            continue
        metric_id = metric.get("id")
        if not isinstance(metric_id, str):
            continue
        facts.append(
            f"{metric_id}={metric.get('actual')} "
            f"(required {metric.get('operator')} {metric.get('expected')})"
        )
    return "; ".join(facts) or "QoR gate has no current metric evidence."


def _expected_quality_gate_ids(
    workspace: Workspace, step_name: str, catalog_gate_ids=None
) -> tuple[str, ...]:
    gate_ids = catalog_gate_ids or QOR_STEP_GATE_IDS.get(step_name, ())
    if step_name != StepEnum.HARDEN.value:
        return gate_ids

    parameters = getattr(getattr(workspace, "parameters", None), "data", {})
    mpc = parameters.get("mpc") if isinstance(parameters, dict) else None
    core_template = mpc.get("core_template") if isinstance(mpc, dict) else None
    return gate_ids if isinstance(core_template, dict) else ()


def quality_gate_items_from_summary(
    workspace: Workspace,
    step_name: str,
    step_directory: Path,
    summary_path: Path,
    gate_ids=None,
) -> list[dict]:
    expected_gate_ids = _expected_quality_gate_ids(workspace, step_name, gate_ids)
    if not expected_gate_ids:
        return []
    step_directory_text = path_text(workspace, step_directory)
    summary = json_read(summary_path)
    gates = {
        gate.get("id"): gate for gate in summary_gates(summary) if isinstance(gate.get("id"), str)
    }
    result = []
    for gate_id in expected_gate_ids:
        gate = gates.get(gate_id)
        if gate is None:
            result.append(
                checklist_item(
                    item_id=f"quality.{gate_id.removeprefix('qor.')}",
                    step=step_name,
                    category="quality_gate",
                    owner="qor",
                    policy=step_gate_policy(gate_id, "unavailable"),
                    state="unavailable",
                    title=gate_id,
                    summary="Current QoR gate is unavailable; rerun analysis for this step.",
                    source={
                        "kind": "qor_gate",
                        "path": path_text(workspace, summary_path),
                        "gate_id": gate_id,
                    },
                )
            )
            continue
        state = gate.get("state")
        state = state if state in {"pass", "failed", "unavailable"} else "unavailable"
        result.append(
            checklist_item(
                item_id=f"quality.{gate_id.removeprefix('qor.')}",
                step=step_name,
                category="quality_gate",
                owner="qor",
                policy=step_gate_policy(gate_id, state, blocking=bool(gate.get("blocking", True))),
                state=state,
                title=str(gate.get("title") or gate_id),
                summary=_gate_summary(gate),
                source={
                    "kind": "qor_gate",
                    "path": path_text(workspace, summary_path),
                    "gate_id": gate_id,
                },
                evidence=_prefixed_evidence(
                    step_directory_text,
                    gate.get("evidence", []),
                    StepDirectories.of(workspace).scan_names(),
                ),
            )
        )
    return result
