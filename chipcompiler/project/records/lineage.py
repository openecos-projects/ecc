"""Resolve project ancestry and classify the scope of verified signoff evidence."""

from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from chipcompiler.data.signoff.evidence import (
    flow_steps,
    inherited_layout_mismatches,
    read_upstream_provenance,
    step_output_verilog,
    verify_hop_handoff,
)
from chipcompiler.data.signoff.models import (
    REQUIRED_PHYSICAL_SIGNOFF_STEPS,
    LineageIssue,
    ResolvedLineageStep,
    SignoffLineageContext,
)
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.project.records.manifest import ManifestWorkspace, ProjectManifest, load_manifest
from chipcompiler.utility.path import path_is_within

_MAX_LINEAGE_DEPTH = 16

_RESOLVABLE_SIGNOFF_STEPS = (
    StepEnum.ROUTING.value,
    StepEnum.FILLER.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.ANTENNA_CHECK.value,
    SkippableStepEnum.POST_ROUTE_LEC.value,
    StepEnum.RCX.value,
    StepEnum.STA.value,
    StepEnum.POWER_ANALYSIS.value,
    StepEnum.EMIR.value,
)


def _load_project_manifest(workspace_dir: Path) -> ProjectManifest | None:
    parent = workspace_dir.parent
    if not (parent / "project.json").is_file():
        return None
    with suppress(Exception):
        return load_manifest(str(parent), blocking=False)
    return None


def _manifest_entry_for_workspace(
    manifest: ProjectManifest | None, workspace_dir: Path
) -> ManifestWorkspace | None:
    if manifest is None:
        return None
    resolved = workspace_dir.resolve()
    for entry in getattr(manifest, "workspaces", ()):
        raw_path = getattr(entry, "workspace_path", "")
        if raw_path:
            with suppress(OSError):
                if Path(raw_path).resolve() == resolved:
                    return entry
        if getattr(entry, "workspace_id", "") == workspace_dir.name:
            return entry
    return None


def _manifest_branch_info(entry: ManifestWorkspace | None) -> tuple[str | None, str | None]:
    if entry is None:
        return None, None
    raw = getattr(entry, "raw", {})
    if not isinstance(raw, Mapping):
        raw = {}
    branch = raw.get("branch_from")
    source_id: str | None = None
    branch_step: str | None = None
    if isinstance(branch, Mapping):
        candidate = branch.get("source_workspace_id")
        if isinstance(candidate, str) and candidate:
            source_id = candidate
        step = branch.get("source_step")
        if isinstance(step, str) and step:
            branch_step = step
    if source_id is None:
        candidate = raw.get("source_workspace_id") or getattr(entry, "source_workspace_id", None)
        if isinstance(candidate, str) and candidate:
            source_id = candidate
    return source_id, branch_step


def _resolve_ancestor_dir(
    project_dir: Path,
    manifest: ProjectManifest | None,
    parent_id: str,
    provenance: Mapping[str, Any] | None,
) -> Path | None:
    candidate: Path | None = None
    if manifest is not None:
        entry = manifest.find_workspace(parent_id)
        if entry is not None and getattr(entry, "workspace_path", ""):
            candidate = Path(entry.workspace_path)
    if candidate is None and isinstance(provenance, Mapping):
        raw_path = provenance.get("source_workspace_path")
        if isinstance(raw_path, str) and raw_path:
            candidate = Path(raw_path)
    if candidate is None:
        candidate = project_dir / parent_id
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    resolved = candidate.resolve()
    if not path_is_within(resolved, project_dir.resolve()):
        return None
    return resolved


def resolve_lineage_records(
    workspace: Any,
    *,
    resolve_lineage: bool = True,
    workspace_id: str | None = None,
    origin_rtl: Callable[[Path], Path | None] | None = None,
) -> SignoffLineageContext:
    """Classify signoff package scope and resolve hash-verified upstream lineage."""
    workspace_dir = Path(workspace.directory).resolve()
    steps = flow_steps(workspace_dir, workspace)
    step_names = [str(s.get("name", "")) for s in steps if s.get("name")]
    step_set = set(step_names)
    has_synthesis = StepEnum.SYNTHESIS.value in step_set
    design = getattr(getattr(workspace, "design", None), "name", "") or ""
    provenance = read_upstream_provenance(workspace_dir)

    manifest = _load_project_manifest(workspace_dir)
    manifest_entry = _manifest_entry_for_workspace(manifest, workspace_dir)
    workspace_id = workspace_id or (
        str(getattr(manifest_entry, "workspace_id", ""))
        if manifest_entry is not None and getattr(manifest_entry, "workspace_id", "")
        else workspace_dir.name
    )
    manifest_source_id, manifest_branch_step = _manifest_branch_info(manifest_entry)

    if isinstance(provenance, Mapping) and provenance.get("mode") == "continuation":
        source_id = str(provenance.get("source_workspace_id") or manifest_source_id or "") or None
        branch_step = str(provenance.get("branch_step") or manifest_branch_step or "") or None
        raw_inherited = provenance.get("inherited_steps", {})
        inherited_steps = dict(raw_inherited) if isinstance(raw_inherited, Mapping) else {}
        chain = tuple(
            {
                "workspace_id": str(hop.get("workspace_id", "")),
                "branch_step": str(hop.get("branch_step", "")),
                "mode": str(hop.get("mode", "continuation")),
                "verified": "local",
            }
            for hop in (provenance.get("lineage_chain") or [])
            if isinstance(hop, Mapping) and hop.get("workspace_id")
        )
        mismatches = inherited_layout_mismatches(workspace_dir, provenance)
        issues = tuple(
            LineageIssue(
                code="inherited_layout_modified",
                title=f"Inherited {mismatch['role']} integrity",
                summary=mismatch["reason"],
                location=mismatch["path"],
                blocking=True,
            )
            for mismatch in mismatches
        )
        return SignoffLineageContext(
            package_scope="continued_from_step",
            workspace_id=workspace_id,
            source_workspace_id=source_id,
            branch_step=branch_step,
            resolve_lineage=resolve_lineage,
            lineage_chain=chain,
            inherited_steps=inherited_steps,
            issues=issues,
        )

    is_bounded_derived = (
        isinstance(provenance, Mapping) and provenance.get("mode") == "bounded"
    ) or (not has_synthesis and manifest_source_id is not None)

    if is_bounded_derived:
        return _resolve_bounded_lineage(
            workspace=workspace,
            workspace_dir=workspace_dir,
            workspace_id=workspace_id,
            design=design,
            step_names=step_names,
            step_set=step_set,
            provenance=provenance,
            manifest=manifest,
            origin_rtl=origin_rtl,
            manifest_source_id=manifest_source_id,
            manifest_branch_step=manifest_branch_step,
            resolve_lineage=resolve_lineage,
        )

    if has_synthesis:
        return SignoffLineageContext(
            package_scope="full_rtl2gds",
            workspace_id=workspace_id,
            source_workspace_id=manifest_source_id,
            branch_step=manifest_branch_step,
            resolve_lineage=resolve_lineage,
        )

    has_origin_def = bool(getattr(getattr(workspace, "design", None), "origin_def", None))
    scope = "def_handoff" if has_origin_def else "post_synthesis_handoff"
    return SignoffLineageContext(
        package_scope=scope,
        workspace_id=workspace_id,
        resolve_lineage=resolve_lineage,
    )


def _resolve_bounded_lineage(
    *,
    workspace: Any,
    workspace_dir: Path,
    workspace_id: str,
    design: str,
    step_names: list[str],
    step_set: set[str],
    provenance: Mapping[str, Any] | None,
    manifest: ProjectManifest | None,
    origin_rtl: Callable[[Path], Path | None] | None,
    manifest_source_id: str | None,
    manifest_branch_step: str | None,
    resolve_lineage: bool,
) -> SignoffLineageContext:
    source_id = (
        str(provenance.get("source_workspace_id") or "") if isinstance(provenance, Mapping) else ""
    ) or manifest_source_id
    branch_step = (
        (str(provenance.get("branch_step") or "") if isinstance(provenance, Mapping) else "")
        or manifest_branch_step
        or (step_names[0] if step_names else None)
    )
    raw_inherited = provenance.get("inherited_steps", {}) if isinstance(provenance, Mapping) else {}
    inherited_steps = dict(raw_inherited) if isinstance(raw_inherited, Mapping) else {}
    missing_physical = [s for s in REQUIRED_PHYSICAL_SIGNOFF_STEPS if s not in step_set]
    has_origin_def = bool(getattr(getattr(workspace, "design", None), "origin_def", None))

    if not resolve_lineage or not source_id:
        fallback_scope = "def_handoff" if has_origin_def else "post_synthesis_handoff"
        return SignoffLineageContext(
            package_scope=fallback_scope,
            workspace_id=workspace_id,
            source_workspace_id=source_id,
            branch_step=branch_step,
            resolve_lineage=resolve_lineage,
            inherited_steps=inherited_steps,
        )

    project_dir = (
        Path(manifest.project_dir).resolve() if manifest is not None else workspace_dir.parent
    )
    resolved_steps: dict[str, ResolvedLineageStep] = {}
    resolved_origin_rtl: Path | None = None
    resolved_origin_ws: str | None = None
    resolved_syn_v: Path | None = None
    resolved_syn_ws: str | None = None
    chain: list[dict[str, str]] = []
    issues: list[LineageIssue] = []

    visited: set[str] = {workspace_id}
    cur_dir = workspace_dir
    cur_ws: Any = workspace
    cur_prov = provenance
    cur_entry_step = step_names[0] if step_names else (branch_step or "")
    next_parent_id: str | None = source_id
    next_branch_step = branch_step or cur_entry_step
    any_verified = False

    for _ in range(_MAX_LINEAGE_DEPTH):
        if not next_parent_id:
            break
        if next_parent_id in visited:
            issues.append(
                LineageIssue(
                    code="lineage_cycle_detected",
                    title="Lineage cycle detected",
                    summary=f"Cyclic ancestor reference at workspace '{next_parent_id}'.",
                    location="project.json",
                    blocking=bool(missing_physical),
                )
            )
            break
        visited.add(next_parent_id)
        parent_dir = _resolve_ancestor_dir(project_dir, manifest, next_parent_id, cur_prov)
        if parent_dir is None:
            issues.append(
                LineageIssue(
                    code="lineage_ancestor_missing",
                    title="Upstream ancestor workspace missing",
                    summary=(
                        f"Ancestor workspace '{next_parent_id}' is missing or outside the project; "
                        + (
                            f"cannot verify upstream steps ({', '.join(missing_physical)})."
                            if missing_physical
                            else "upstream RTL/synthesis provenance could not be verified."
                        )
                    ),
                    location=f"project.json:{next_parent_id}",
                    blocking=bool(missing_physical),
                )
            )
            break

        parent_steps = flow_steps(parent_dir)
        verified, reason = verify_hop_handoff(
            cur_dir, cur_ws, cur_prov, cur_entry_step, parent_dir, parent_steps, design
        )
        chain.append(
            {
                "workspace_id": next_parent_id,
                "branch_step": next_branch_step,
                "mode": "lineage",
                "verified": "sha256" if verified else "mismatch",
            }
        )
        if not verified:
            issues.append(
                LineageIssue(
                    code="lineage_digest_mismatch",
                    title="Upstream lineage hash mismatch",
                    summary=(
                        f"Handoff from ancestor '{next_parent_id}' failed verification: {reason}"
                    ),
                    location=f"{next_parent_id}",
                    blocking=True,
                )
            )
            break

        parent_prov = read_upstream_provenance(parent_dir)
        parent_mismatches = inherited_layout_mismatches(parent_dir, parent_prov)
        if parent_mismatches:
            for mismatch in parent_mismatches:
                issues.append(
                    LineageIssue(
                        code="inherited_layout_modified",
                        title=f"Ancestor {next_parent_id} layout integrity",
                        summary=mismatch["reason"],
                        location=f"{next_parent_id}/{mismatch['path']}",
                        blocking=True,
                    )
                )
            break

        any_verified = True
        parent_dirs = StepDirectories.from_records(parent_dir, parent_steps)
        parent_states = {
            str(s.get("name", "")): str(s.get("state", "")) for s in parent_steps if s.get("name")
        }
        for step_name in _RESOLVABLE_SIGNOFF_STEPS:
            if step_name in step_set or step_name in resolved_steps:
                continue
            if parent_states.get(step_name) == StateEnum.Success.value:
                resolved_steps[step_name] = ResolvedLineageStep(
                    step_name=step_name,
                    workspace_id=next_parent_id,
                    workspace_dir=parent_dir,
                    step_dir=parent_dirs.path(step_name),
                    state=StateEnum.Success.value,
                )

        if StepEnum.SYNTHESIS.value in parent_states and resolved_syn_v is None:
            syn_v = step_output_verilog(parent_dir, parent_steps, StepEnum.SYNTHESIS.value, design)
            if syn_v is not None and syn_v.is_file():
                resolved_syn_v = syn_v
                resolved_syn_ws = next_parent_id
            orig_rtl = origin_rtl(parent_dir) if origin_rtl else None
            if orig_rtl is not None and orig_rtl.is_file():
                resolved_origin_rtl = orig_rtl
                resolved_origin_ws = next_parent_id
            break

        parent_entry = _manifest_entry_for_workspace(manifest, parent_dir)
        parent_source_id, parent_branch = _manifest_branch_info(parent_entry)
        if isinstance(parent_prov, Mapping) and parent_prov.get("source_workspace_id"):
            parent_source_id = str(parent_prov["source_workspace_id"])
            parent_branch = str(parent_prov.get("branch_step") or parent_branch or "")
        if not parent_source_id:
            break
        parent_step_names = [str(s.get("name", "")) for s in parent_steps if s.get("name")]
        cur_dir = parent_dir
        cur_ws = None
        cur_prov = parent_prov
        cur_entry_step = parent_step_names[0] if parent_step_names else (parent_branch or "")
        next_parent_id = parent_source_id
        next_branch_step = parent_branch or cur_entry_step

    unresolved_physical = [step for step in missing_physical if step not in resolved_steps]
    if any_verified and not issues and not unresolved_physical:
        scope = "bounded_with_lineage"
    elif not missing_physical and not any(issue.blocking for issue in issues):
        scope = (
            "bounded_with_lineage"
            if any_verified
            else ("def_handoff" if has_origin_def else "post_synthesis_handoff")
        )
    else:
        scope = "bounded_with_lineage"

    return SignoffLineageContext(
        package_scope=scope,
        workspace_id=workspace_id,
        source_workspace_id=source_id,
        branch_step=branch_step,
        resolve_lineage=resolve_lineage,
        lineage_chain=tuple(chain),
        inherited_steps=inherited_steps,
        resolved_steps=resolved_steps,
        resolved_origin_rtl=resolved_origin_rtl,
        resolved_origin_workspace_id=resolved_origin_ws,
        resolved_synthesis_verilog=resolved_syn_v,
        resolved_synthesis_workspace_id=resolved_syn_ws,
        issues=tuple(issues),
    )


def find_lineage_dependents(project_dir: Path | str, workspace_id: str) -> list[str]:
    """Return active bounded workspaces in *project_dir* that still depend on *workspace_id*.

    Continuation forks materialize their own hardlinked step artifacts and remain
    independent after parent deletion, so only bounded workspaces referencing
    *workspace_id* are reported.
    """
    project = Path(project_dir).resolve()
    with suppress(Exception):
        manifest = load_manifest(str(project), blocking=False)
        dependents: list[str] = []
        for entry in manifest.active_workspaces():
            candidate_id = getattr(entry, "workspace_id", "")
            if not candidate_id or candidate_id == workspace_id:
                continue
            ws_dir = Path(entry.workspace_path) if entry.workspace_path else project / candidate_id
            if not ws_dir.is_dir():
                continue
            prov = read_upstream_provenance(ws_dir)
            if isinstance(prov, Mapping):
                if prov.get("mode") != "bounded":
                    continue
                referenced = {str(prov.get("source_workspace_id", ""))}
                for hop in prov.get("lineage_chain") or []:
                    if isinstance(hop, Mapping) and hop.get("workspace_id"):
                        referenced.add(str(hop["workspace_id"]))
                if workspace_id in referenced:
                    dependents.append(candidate_id)
                continue
            source_id, _branch_step = _manifest_branch_info(entry)
            if source_id != workspace_id:
                continue
            steps = flow_steps(ws_dir)
            step_names = {str(s.get("name", "")) for s in steps if s.get("name")}
            if step_names and StepEnum.SYNTHESIS.value not in step_names:
                dependents.append(candidate_id)
        return sorted(dependents)
    return []
