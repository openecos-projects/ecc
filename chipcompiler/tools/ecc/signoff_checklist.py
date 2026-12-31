"""Current-output signoff checklist construction.

QoR owns chip-quality gate calculations. This module only references those
gate results and owns the separate flow, artifact, and provenance checks needed
to assemble a signoff package.
"""

import re
from pathlib import Path

from chipcompiler.analysis.qor.gate_catalog import QOR_STEP_GATE_IDS
from chipcompiler.analysis.signoff.checklist import lineage_checklist_items, tag_inherited_item
from chipcompiler.analysis.signoff.gates import (
    checklist_item,
    file_state,
    path_text,
    step_directory,
)
from chipcompiler.analysis.signoff.gates import (
    quality_gate_items_from_summary as _quality_gate_items_from_summary,
)
from chipcompiler.analysis.signoff.readiness import reconcile_checker_qor
from chipcompiler.data.artifacts.names import QOR_SUMMARY_FILENAME
from chipcompiler.data.checklist import CHECKLIST_FILENAME, Checklist
from chipcompiler.data.flow.definition import rtl2gds_step_names
from chipcompiler.data.signoff.evidence import resolve_step_dir
from chipcompiler.data.signoff.models import SignoffLineageContext
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import (
    ADVISORY_FLOW_STEPS,
    POST_HARDEN_STEPS,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
)
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.project.records.lineage import resolve_lineage_records
from chipcompiler.storage.artifacts.freshness import evaluate_workspace_freshness
from chipcompiler.tools.ecc.emir_checklist import emir_checklist_items
from chipcompiler.tools.ecc.gds_merge import (
    reconcile_harden_gds_merge_items,
)
from chipcompiler.tools.ecc.lec_gates import (
    inserted_lec_results as _inserted_lec_results,
)
from chipcompiler.tools.ecc.lec_gates import lec_artifact_items as _lec_artifact_items
from chipcompiler.tools.ecc.lec_gates import lec_result_items as _lec_result_items
from chipcompiler.tools.ecc.lec_gates import (
    requires_post_route_lec as _requires_post_route_lec,
)
from chipcompiler.tools.ecc.signoff.artifacts import _builds_design as _builds_design
from chipcompiler.tools.ecc.signoff.artifacts import _step_artifact_items
from chipcompiler.tools.ecc.signoff.lec import evaluate_post_route_lec, inherited_lec_items
from chipcompiler.utility import json_read
from chipcompiler.utility.filelist import resolve_initial_rtl

_REQUIRED_FLOW_STEPS = (
    StepEnum.ROUTING.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.FILLER.value,
    SkippableStepEnum.POST_ROUTE_LEC.value,
    StepEnum.RCX.value,
    StepEnum.STA.value,
    StepEnum.HARDEN.value,
)

_CONFIG_FILENAMES = {
    "db": "db_ecc.json",
    StepEnum.RCX.value: "rcx_ecc.json",
    StepEnum.STA.value: "sta_ecc.json",
}


def _quality_gate_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    directory = step_directory(step)
    summary_path = step.analysis.qor_summary
    return _quality_gate_items_from_summary(
        workspace,
        step.name,
        directory,
        Path(summary_path) if summary_path else directory / "analysis" / QOR_SUMMARY_FILENAME,
    )


def refresh_step_checklist(workspace: Workspace, step: WorkspaceStep) -> bool:
    passed = write_step_checklist(workspace, step)
    rebuild_home_checklist(workspace)
    return passed


def write_step_checklist(workspace: Workspace, step: WorkspaceStep) -> bool:
    """Write only the step's evidence, leaving the workspace aggregate to the parent."""
    from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items

    checklist_path = Path(step.checklist.path or step_directory(step) / CHECKLIST_FILENAME)
    checklist_path.parent.mkdir(parents=True, exist_ok=True)
    checklist = Checklist(checklist_path)
    if step.name in POST_HARDEN_STEPS:
        items = post_harden_step_checklist_items(workspace, step)
    else:
        items = [*_quality_gate_items(workspace, step), *_step_artifact_items(workspace, step)]
        if step.name == StepEnum.EMIR.value:
            items.extend(emir_checklist_items(workspace, step_directory(step)))
        if step.name in ADVISORY_FLOW_STEPS:
            items.extend(item for item in _flow_items(workspace) if item["step"] == step.name)
    step.checklist.checklist = checklist.replace(items)
    return not any(item["blocked"] for item in step.checklist.checklist)


def _flow_items(workspace: Workspace, *, require_lec: bool | None = None) -> list[dict]:
    flow = getattr(workspace, "flow", None)
    states = {
        item.get("name"): item.get("state")
        for item in (flow.steps() if flow is not None else [])
        if isinstance(item.get("name"), str)
    }
    canonical = list(rtl2gds_step_names())
    window = _ledger_step_window(states, canonical)
    items = []
    for step in (*_REQUIRED_FLOW_STEPS, *sorted(ADVISORY_FLOW_STEPS)):
        if step in canonical and window is not None:
            index = canonical.index(step)
            if not window[0] <= index <= window[1]:
                # A bounded flow (for example starting at filler) does not own
                # steps outside its ledger range; those were done upstream.
                continue
        if step in ADVISORY_FLOW_STEPS and step not in states:
            continue
        skipped = states.get(step) == StateEnum.Skipped.value
        if step == SkippableStepEnum.POST_ROUTE_LEC.value and not skipped:
            if require_lec is None:
                require_lec = step in states and _requires_post_route_lec(workspace)
            if not require_lec:
                continue
        advisory = step in ADVISORY_FLOW_STEPS or skipped
        state = "pass"
        if states.get(step) != StateEnum.Success.value:
            state = "warning" if advisory else "failed"
        if skipped:
            summary = (
                "Step was deliberately skipped for this flow run; "
                "its signoff evidence is unavailable."
            )
        elif state == "pass":
            summary = (
                "Advisory analysis completed; review its report and coverage. "
                "Execution success is not a signoff verdict."
                if advisory
                else "Required flow stage completed successfully."
            )
        else:
            summary = (
                f"Advisory analysis state is {states.get(step) or 'missing'}."
                if advisory
                else f"Current flow state is {states.get(step) or 'missing'}."
            )
        items.append(
            checklist_item(
                item_id=f"flow.{step.lower()}.completed",
                step=step,
                category="flow",
                owner="checklist",
                policy="warn" if advisory else "block",
                state=state,
                title=f"{step} flow completed",
                summary=summary,
                source={"kind": "flow", "path": "home/flow.json", "step": step},
                evidence=[{"kind": "flow", "path": "home/flow.json", "selector": f"/steps/{step}"}],
            )
        )
    return items


def _ledger_step_window(states: dict[str, object], canonical: list[str]) -> tuple[int, int] | None:
    indices = [canonical.index(name) for name in states if name in canonical]
    if not indices:
        return None
    return min(indices), max(indices)


def _workspace_items(workspace: Workspace) -> list[dict]:
    workspace_directory = Path(workspace.directory)
    origin_directory = workspace_directory / "origin"
    design = getattr(workspace, "design", None)
    pdk = getattr(workspace, "pdk", None)
    config = getattr(workspace, "config", {})
    config = config if isinstance(config, dict) else {}
    origin_sdc = getattr(pdk, "sdc", None)
    if not origin_sdc:
        origin_sdc = next(iter(sorted(origin_directory.glob("*.sdc"))), None)
    config_keys = ("db", StepEnum.RCX.value, StepEnum.STA.value)
    inputs = (
        (
            "provenance.initial.rtl",
            "Initial RTL",
            resolve_initial_rtl(
                getattr(design, "input_filelist", None),
                getattr(design, "origin_verilog", None),
                origin_directory,
            ),
        ),
        ("provenance.initial.sdc", "Initial SDC", origin_sdc),
        *(
            (
                f"configuration.{key.lower()}",
                f"Configuration {key}",
                config.get(key, workspace_directory / "config" / _CONFIG_FILENAMES[key]),
            )
            for key in config_keys
        ),
    )
    items = []
    for item_id, title, path in inputs:
        state, summary = file_state(path)
        category = "configuration" if item_id.startswith("configuration.") else "provenance"
        items.append(
            checklist_item(
                item_id=item_id,
                step="workspace",
                category=category,
                owner="checklist",
                policy="block",
                state=state,
                title=title,
                summary=summary,
                source={"kind": category, "path": path_text(workspace, path)},
                evidence=[{"kind": category, "path": path_text(workspace, path)}] if path else [],
            )
        )
    return items


def _package_items(resource_issues) -> list[dict]:
    items = []
    for issue in resource_issues or []:
        if getattr(issue, "kind", "") == "flow":
            continue
        required = bool(getattr(issue, "required", False))
        destination = str(getattr(issue, "destination", "resource"))
        label = str(getattr(issue, "label", "Signoff package resource"))
        location = str(getattr(issue, "location", destination))
        reason = str(getattr(issue, "reason", "Package resource requires attention."))
        item_id = re.sub(r"[^a-z0-9]+", ".", f"package.{destination}".lower()).strip(".")
        items.append(
            checklist_item(
                item_id=item_id,
                step="workspace",
                category=(
                    "report"
                    if getattr(issue, "kind", "") in {"analysis", "freshness"}
                    else "artifact"
                ),
                owner="checklist",
                policy="block" if required else "warn",
                state="failed" if required else "warning",
                title=label,
                summary=reason,
                source={"kind": "package", "path": location, "destination": destination},
                evidence=[{"kind": "package", "path": location, "destination": destination}],
            )
        )
    return items


def rebuild_home_checklist(
    workspace: Workspace,
    resource_issues=None,
    *,
    persist: bool = True,
    resolve_lineage: bool = True,
    lineage: SignoffLineageContext | None = None,
) -> dict:
    """Replace the aggregate workspace checklist from current step snapshots."""
    workspace_dir = Path(workspace.directory)
    if lineage is None:
        lineage = resolve_lineage_records(workspace, resolve_lineage=resolve_lineage)
    items = []
    loaded_step_checklists = set()
    # The recorded post_route_lec is recomputed fresh below.
    directories = StepDirectories.of(workspace)
    post_route_lec_dir = directories.name(SkippableStepEnum.POST_ROUTE_LEC.value)
    for directory in directories.scan_names():
        if directory == post_route_lec_dir:
            continue
        data = json_read(workspace_dir / directory / CHECKLIST_FILENAME)
        if data.get("schema_version") == 3 and data.get("kind") == "signoff_checklist":
            loaded_step_checklists.add(directory)
            items.extend(item for item in data.get("checklist", []) if isinstance(item, dict))
    # Every inserted LEC the ledger records is required and judged fresh: a
    # saved verdict may be stale, and its step checklist may be missing.
    inserted = _inserted_lec_results(workspace)
    items = [
        item
        for item in items
        if not (
            item.get("step") in inserted
            and item.get("id") == f"artifact.{str(item['step']).lower()}.result"
        )
    ]
    for step_name, result_json in inserted.items():
        items.extend(_lec_artifact_items(workspace, step_name, result_json, None, None))
    lec = evaluate_post_route_lec(workspace_dir, workspace=workspace)
    if lec.required:
        items.extend(
            _lec_result_items(SkippableStepEnum.POST_ROUTE_LEC.value, lec.status, lec.source)
        )
    emir = StepEnum.EMIR.value
    if (
        emir in directories.by_step
        and directories.name(emir) not in loaded_step_checklists
        and emir not in lineage.resolved_steps
    ):
        items.extend(emir_checklist_items(workspace, directories.path(emir)))
    items.extend(_flow_items(workspace, require_lec=lec.required))
    items.extend(_workspace_items(workspace))
    items.extend(lineage_checklist_items(workspace, lineage, lec_items=inherited_lec_items))
    steps = workspace.flow.steps()
    freshness = evaluate_workspace_freshness(workspace_dir, steps, lineage=lineage)
    if freshness.stale_steps:
        items.append(
            checklist_item(
                item_id="freshness.upstream_stale",
                step="workspace",
                category="flow",
                owner="checklist",
                policy="block",
                state="failed",
                title="Stale upstream inputs",
                summary=f"Stale: {', '.join(freshness.stale_steps)}. {freshness.rerun_cmd}",
                source={
                    "kind": "flow",
                    "path": "home/flow.json",
                    "step": freshness.earliest_step,
                    "rerun_cmd": freshness.rerun_cmd,
                },
            )
        )

    # Replace cached quality gates only after both local and inherited snapshots are loaded.
    live = {"drc", "lvs", "rcx", "sta"}
    items = [i for i in items if i.get("category") != "quality_gate" or i.get("step") not in live]
    rows = {row["name"]: row for row in steps}
    local_steps = set(rows)
    for name in QOR_STEP_GATE_IDS:
        directory, owner, _ = resolve_step_dir(
            workspace_dir, directories, lineage, name, local_steps=local_steps
        )
        if name in POST_HARDEN_STEPS or (
            name not in live and directory.name in loaded_step_checklists
        ):
            continue
        resolved = lineage.resolved_steps.get(name)
        producer = Workspace(directory=resolved.workspace_dir) if resolved else workspace
        gates = None
        if name in {"drc", "lvs", "sta"}:
            row = resolved.checker_record() if resolved else rows.get(name)
            gates = reconcile_checker_qor(producer.directory, row) if row else {}
        refreshed = _quality_gate_items_from_summary(
            producer,
            name,
            directory,
            directory / "analysis" / QOR_SUMMARY_FILENAME,
            gates=gates,
        )
        if owner:
            refreshed = [tag_inherited_item(i, owner) for i in refreshed]
        items.extend(refreshed)
    items.extend(_package_items(resource_issues))
    items = reconcile_harden_gds_merge_items(workspace_dir, items)

    # Package errors are refreshed as a group.  Deduplicate by requirement id
    # so resource collection cannot leave stale copies behind.
    deduplicated = {}
    for item in items:
        if isinstance(item, dict):
            deduplicated[item.get("id")] = item
    from chipcompiler.data.checklist import workspace_checklist_path

    checklist_path = workspace_checklist_path(workspace_dir)
    if persist:
        checklist_path.parent.mkdir(parents=True, exist_ok=True)
    from chipcompiler.tools.ecc.checklist_render import render_checklist

    return render_checklist(checklist_path, deduplicated.values(), persist=persist)
