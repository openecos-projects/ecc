"""Project inherited gate results and scope issues into the workspace checklist."""

from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any

from chipcompiler.analysis.signoff.gates import checklist_item
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.signoff.models import REQUIRED_PHYSICAL_SIGNOFF_STEPS, SignoffLineageContext
from chipcompiler.data.types import SkippableStepEnum, StateEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.provenance import upstream_provenance_path
from chipcompiler.utility import json_read


def _scope_summary(lineage: SignoffLineageContext) -> str:
    if lineage.package_scope == "continued_from_step":
        origin = (
            f"{lineage.source_workspace_id}@{lineage.branch_step}"
            if lineage.source_workspace_id and lineage.branch_step
            else lineage.source_workspace_id or "upstream workspace"
        )
        return (
            f"Signoff package scope: continued_from_step (upstream steps inherited from {origin})."
        )
    if lineage.package_scope == "bounded_with_lineage":
        origin = lineage.source_workspace_id or "upstream workspace"
        return (
            f"Signoff package scope: bounded_with_lineage "
            f"(hash-verified upstream deliverables resolved from {origin})."
        )
    if lineage.package_scope == "def_handoff":
        return (
            "Signoff package scope: def_handoff "
            "(external post-synthesis/DEF entry without upstream synthesis)."
        )
    if lineage.package_scope == "post_synthesis_handoff":
        return (
            "Signoff package scope: post_synthesis_handoff "
            "(external gate-level netlist entry without upstream synthesis)."
        )
    return "Signoff package scope: full_rtl2gds."


def tag_inherited_item(item: Mapping[str, Any], workspace_id: str) -> dict[str, Any]:
    copied = dict(item)
    source = copied.get("source")
    tagged_source = dict(source) if isinstance(source, Mapping) else {}
    tagged_source["workspace_id"] = workspace_id
    tagged_source["inherited"] = True
    copied["source"] = tagged_source
    return copied


def lineage_checklist_items(
    workspace: Any,
    lineage: SignoffLineageContext,
    *,
    lec_items: Callable[[Workspace, SignoffLineageContext], list[dict]],
) -> list[dict[str, Any]]:
    """Build checklist items from verified lineage steps, scope, and integrity checks."""
    items: list[dict[str, Any]] = []
    if lineage.lec_ownership_unresolved:
        items.extend(lec_items(workspace, lineage))

    for step_name, resolved in sorted(lineage.resolved_steps.items()):
        if step_name == SkippableStepEnum.POST_ROUTE_LEC.value:
            results = lec_items(workspace, lineage)
            items.extend(tag_inherited_item(entry, resolved.workspace_id) for entry in results)
        else:
            step_checklist = json_read(resolved.step_dir / CHECKLIST_FILENAME)
            if (
                step_checklist.get("schema_version") == 3
                and step_checklist.get("kind") == "signoff_checklist"
                and isinstance(step_checklist.get("checklist"), list)
            ):
                for entry in step_checklist["checklist"]:
                    if isinstance(entry, Mapping):
                        items.append(tag_inherited_item(deepcopy(entry), resolved.workspace_id))

        if (
            step_name in REQUIRED_PHYSICAL_SIGNOFF_STEPS
            or step_name == SkippableStepEnum.POST_ROUTE_LEC.value
        ):
            items.append(
                checklist_item(
                    item_id=f"flow.{step_name.lower()}.completed",
                    step=step_name,
                    category="flow",
                    owner="checklist",
                    policy="block",
                    state="pass" if resolved.state == StateEnum.Success.value else "failed",
                    title=f"{step_name} flow completed",
                    summary=f"Inherited from hash-verified ancestor '{resolved.workspace_id}'.",
                    source={
                        "kind": "flow",
                        "path": "home/flow.json",
                        "step": step_name,
                        "workspace_id": resolved.workspace_id,
                        "inherited": True,
                    },
                    evidence=[
                        {
                            "kind": "flow",
                            "path": f"{resolved.workspace_id}/home/flow.json",
                            "selector": f"/steps/{step_name}",
                        }
                    ],
                )
            )

    if lineage.package_scope != "full_rtl2gds":
        prov_path = upstream_provenance_path(workspace.directory)
        source_path = f"home/{prov_path.name}" if prov_path.is_file() else "home/flow.json"
        items.append(
            checklist_item(
                item_id="provenance.package_scope",
                step="workspace",
                category="provenance",
                owner="checklist",
                policy="warn",
                state="pass",
                title="Signoff package scope",
                summary=_scope_summary(lineage),
                source={"kind": "provenance", "path": source_path},
                evidence=[{"kind": "provenance", "path": source_path}],
            )
        )

    for issue in lineage.issues:
        items.append(
            checklist_item(
                item_id=f"provenance.{issue.code}",
                step="workspace",
                category="provenance",
                owner="checklist",
                policy="block" if issue.blocking else "warn",
                state="failed" if issue.blocking else "warning",
                title=issue.title,
                summary=issue.summary,
                source={"kind": "provenance", "path": issue.location},
                evidence=[{"kind": "provenance", "path": issue.location}],
            )
        )

    return items
