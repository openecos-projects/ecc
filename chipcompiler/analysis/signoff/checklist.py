"""Project inherited gate results and scope issues into the workspace checklist."""

from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from chipcompiler.analysis.signoff.gates import checklist_item, quality_gate_items_from_summary
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.signoff.models import REQUIRED_PHYSICAL_SIGNOFF_STEPS, SignoffLineageContext
from chipcompiler.data.types import SkippableStepEnum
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


def _tag_inherited_item(item: Mapping[str, Any], workspace_id: str) -> dict[str, Any]:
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
    qor_step_gate_ids: Mapping[str, tuple[str, ...]],
    qor_summary_filename: str,
    lec_items: Callable[[Workspace, str, Path | None], list[dict]],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Build checklist items from verified lineage steps, scope, and integrity checks."""
    items: list[dict[str, Any]] = []
    resolved_names: set[str] = set()
    design = getattr(getattr(workspace, "design", None), "name", "") or ""

    for step_name, resolved in sorted(lineage.resolved_steps.items()):
        resolved_names.add(step_name)
        if step_name == SkippableStepEnum.POST_ROUTE_LEC.value:
            result_dir = resolved.step_dir / "output"
            preferred = result_dir / f"{design}_{step_name}_result.json" if design else None
            if preferred is not None and preferred.is_file():
                result_json: Path | None = preferred
            else:
                matches = sorted(result_dir.glob("*_result.json")) if result_dir.is_dir() else []
                result_json = matches[0] if len(matches) == 1 else None
            ancestor_proxy = Workspace(directory=resolved.workspace_dir)
            results = lec_items(ancestor_proxy, step_name, result_json)
            items.extend(_tag_inherited_item(entry, resolved.workspace_id) for entry in results)
        else:
            step_checklist = json_read(resolved.step_dir / CHECKLIST_FILENAME)
            if (
                step_checklist.get("schema_version") == 3
                and step_checklist.get("kind") == "signoff_checklist"
                and isinstance(step_checklist.get("checklist"), list)
            ):
                for entry in step_checklist["checklist"]:
                    if isinstance(entry, Mapping):
                        items.append(_tag_inherited_item(deepcopy(entry), resolved.workspace_id))
            elif step_name in qor_step_gate_ids:
                ancestor_proxy = Workspace(directory=resolved.workspace_dir)
                backfilled = quality_gate_items_from_summary(
                    ancestor_proxy,
                    step_name,
                    resolved.step_dir,
                    resolved.step_dir / "analysis" / qor_summary_filename,
                    gate_ids=qor_step_gate_ids[step_name],
                )
                items.extend(
                    _tag_inherited_item(entry, resolved.workspace_id) for entry in backfilled
                )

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
                    state="pass",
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

    return items, resolved_names
