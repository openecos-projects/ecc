"""Hash-verified signoff lineage resolution and scope classification."""

from collections.abc import Iterator, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data import SkippableStepEnum, StateEnum, StepEnum, Workspace
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.flow.document import load_flow_document
from chipcompiler.data.step import StepDirectories, is_step_directory_name
from chipcompiler.engine.workspace.provenance import (
    _accepted_attempt_id,
    bounded_origin,
    read_upstream_provenance,
    upstream_provenance_path,
    verify_inherited_layout_integrity,
)
from chipcompiler.project.manifest import load_manifest
from chipcompiler.tools.ecc.builder import QOR_SUMMARY_FILENAME
from chipcompiler.utility import file_digest, json_read
from chipcompiler.utility.filelist import resolve_initial_rtl
from chipcompiler.utility.path import path_is_within

_MAX_LINEAGE_DEPTH = 16
_LEC = SkippableStepEnum.POST_ROUTE_LEC.value

_DESIGN_PRODUCING_STEPS = (
    StepEnum.SYNTHESIS.value,
    StepEnum.PRE_FLOORPLAN.value,
    StepEnum.MACRO_PLACEMENT.value,
    StepEnum.POST_FLOORPLAN.value,
    StepEnum.FLOORPLAN.value,
    StepEnum.PREPLACE.value,
    StepEnum.PLACEMENT.value,
    SkippableStepEnum.DIFF_OPT.value,
    StepEnum.DIFF_SIZING.value,
    StepEnum.CTS.value,
    StepEnum.LEGALIZATION.value,
    SkippableStepEnum.TIMING_OPT.value,
    StepEnum.ROUTING.value,
    StepEnum.FILLER.value,
)

_DESIGN_PRODUCING_SET = frozenset(_DESIGN_PRODUCING_STEPS)

_RESOLVABLE_SIGNOFF_STEPS = (
    StepEnum.ROUTING.value,
    StepEnum.FILLER.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.ANTENNA_CHECK.value,
    _LEC,
    StepEnum.RCX.value,
    StepEnum.STA.value,
    StepEnum.POWER_ANALYSIS.value,
    StepEnum.EMIR.value,
)

_REQUIRED_PHYSICAL_SIGNOFF_STEPS = (
    StepEnum.ROUTING.value,
    StepEnum.FILLER.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.RCX.value,
    StepEnum.STA.value,
)

_NETLIST_ONLY_ENTRY_STEPS = frozenset({StepEnum.PRE_FLOORPLAN.value, StepEnum.FLOORPLAN.value})


@dataclass(frozen=True)
class ResolvedLineageStep:
    """One upstream signoff step resolved from a hash-verified ancestor workspace."""

    step_name: str
    workspace_id: str
    workspace_dir: Path
    step_dir: Path
    state: str
    inherited: bool = True


@dataclass(frozen=True)
class LineageIssue:
    """Integrity or availability finding from signoff lineage verification."""

    code: str
    title: str
    summary: str
    location: str
    blocking: bool = True


@dataclass(frozen=True)
class SignoffLineageContext:
    """Unified signoff provenance and cross-workspace resolution context."""

    package_scope: str
    workspace_id: str
    source_workspace_id: str | None = None
    branch_step: str | None = None
    resolve_lineage: bool = True
    lineage_chain: tuple[dict[str, str], ...] = ()
    inherited_steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    resolved_steps: dict[str, ResolvedLineageStep] = field(default_factory=dict)
    lec_ownership_unresolved: bool = False
    resolved_origin_rtl: Path | None = None
    resolved_origin_workspace_id: str | None = None
    resolved_synthesis_verilog: Path | None = None
    resolved_synthesis_workspace_id: str | None = None
    issues: tuple[LineageIssue, ...] = ()
    # Live hashes from this resolution only; never trust a persisted digest on its own.
    verified_digests: dict[Path, tuple[str, int]] = field(default_factory=dict)

    @property
    def has_blocking_issues(self) -> bool:
        return any(issue.blocking for issue in self.issues)

    def to_summary_dict(self) -> dict[str, Any]:
        """Serialize public provenance metadata without exposing host absolute paths."""
        resolved_map = {
            name: {
                "workspace_id": step.workspace_id,
                "directory": step.step_dir.name,
                "state": step.state,
            }
            for name, step in sorted(self.resolved_steps.items())
        }
        return {
            "packageScope": self.package_scope,
            "workspaceId": self.workspace_id,
            **({"sourceWorkspaceId": self.source_workspace_id} if self.source_workspace_id else {}),
            **({"branchStep": self.branch_step} if self.branch_step else {}),
            "lineage": [
                {
                    "workspaceId": hop["workspace_id"],
                    **({"branchStep": hop["branch_step"]} if hop.get("branch_step") else {}),
                    **({"mode": hop["mode"]} if hop.get("mode") else {}),
                    **({"verified": hop["verified"]} if hop.get("verified") else {}),
                }
                for hop in self.lineage_chain
                if hop.get("workspace_id")
            ],
            "inheritedSteps": sorted(self.inherited_steps),
            "resolvedSteps": resolved_map,
            "resolvedFromLineage": bool(self.resolved_steps or self.resolved_synthesis_verilog),
        }


def _canonical_step_names() -> list[str]:
    try:
        from chipcompiler.rtl2gds import rtl2gds_step_names

        return list(rtl2gds_step_names())
    except Exception:
        return []


def signoff_flow_steps(workspace_dir: Path, workspace: Any = None) -> list[dict[str, Any]]:
    flow = getattr(workspace, "flow", None)
    if flow is not None:
        steps_fn = getattr(flow, "steps", None)
        if callable(steps_fn):
            with suppress(FileNotFoundError, ValueError):
                steps = steps_fn()
                if isinstance(steps, list) and steps:
                    return [dict(item) for item in steps if isinstance(item, Mapping)]
        raw = getattr(flow, "data", None)
        if isinstance(raw, Mapping) and isinstance(raw.get("steps"), list):
            return [dict(item) for item in raw["steps"] if isinstance(item, Mapping)]
    try:
        document = load_flow_document(workspace_dir / "home" / "flow.json", validate_records=False)
    except Exception:
        return []
    steps = document.get("steps", [])
    return (
        [dict(item) for item in steps if isinstance(item, Mapping)]
        if isinstance(steps, list)
        else []
    )


def _load_project_manifest(workspace_dir: Path):
    parent = workspace_dir.parent
    if not (parent / "project.json").is_file():
        return None
    with suppress(Exception):
        return load_manifest(str(parent), blocking=False)
    return None


def _manifest_entry_for_workspace(manifest: Any, workspace_dir: Path):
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


def _manifest_branch_info(entry: Any) -> tuple[str | None, str | None]:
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
    manifest: Any,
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


def _find_output_file(
    output_dir: Path,
    design: str,
    step_name: str,
    *,
    preferred_suffixes: tuple[str, ...],
    glob_patterns: tuple[str, ...],
) -> Path | None:
    if not output_dir.is_dir():
        return None
    if design:
        for suffix in preferred_suffixes:
            preferred = output_dir / f"{design}_{step_name}{suffix}"
            if preferred.is_file():
                return preferred
    for pattern in glob_patterns:
        matches = sorted(path for path in output_dir.glob(pattern) if path.is_file())
        if len(matches) == 1:
            return matches[0]
    return None


def _step_output_verilog(
    workspace_dir: Path, steps: list[dict[str, Any]], step_name: str, design: str
) -> Path | None:
    step_dir = StepDirectories.from_records(workspace_dir, steps).path(step_name)
    return _find_output_file(
        step_dir / "output",
        design,
        step_name,
        preferred_suffixes=(".v.gz", ".v"),
        glob_patterns=("*.v.gz", "*.v"),
    )


def _step_output_def(
    workspace_dir: Path, steps: list[dict[str, Any]], step_name: str, design: str
) -> Path | None:
    step_dir = StepDirectories.from_records(workspace_dir, steps).path(step_name)
    return _find_output_file(
        step_dir / "output",
        design,
        step_name,
        preferred_suffixes=(".def.gz", ".def"),
        glob_patterns=("*.def.gz", "*.def"),
    )


def _predecessor_design_step(parent_steps: list[dict[str, Any]], entry_step: str) -> str | None:
    canonical = _canonical_step_names()
    parent_order = [str(s.get("name", "")) for s in parent_steps if s.get("name")]
    parent_states = {
        str(s.get("name", "")): str(s.get("state", "")) for s in parent_steps if s.get("name")
    }
    if entry_step in parent_order:
        prefix = parent_order[: parent_order.index(entry_step)]
    elif canonical and entry_step in canonical:
        cutoff = canonical.index(entry_step)
        prefix = [
            name for name in parent_order if name in canonical and canonical.index(name) < cutoff
        ]
    else:
        prefix = parent_order
    for candidate in reversed(prefix):
        if (
            candidate in _DESIGN_PRODUCING_SET
            and parent_states.get(candidate) == StateEnum.Success.value
        ):
            return candidate
    return None


def _origin_entry_files(
    workspace_dir: Path,
    workspace: Any,
    provenance: Mapping[str, Any] | None,
) -> tuple[Path | None, Path | None]:
    origin_dir = workspace_dir / "origin"
    design_obj = getattr(workspace, "design", None) if workspace is not None else None
    entry_v: Path | None = None
    entry_def: Path | None = None
    if design_obj is not None:
        raw_v = getattr(design_obj, "origin_verilog", None)
        if raw_v and Path(raw_v).is_file():
            entry_v = Path(raw_v)
        raw_def = getattr(design_obj, "origin_def", None)
        if raw_def and Path(raw_def).is_file():
            entry_def = Path(raw_def)
    inputs = provenance.get("entry_inputs") if provenance else None

    def recorded_file(role: str) -> Path | None:
        record = inputs.get(role) if isinstance(inputs, Mapping) else None
        path = record.get("path") if isinstance(record, Mapping) else None
        if not isinstance(path, str) or Path(path).is_absolute():
            return None
        candidate = workspace_dir / path
        if path_is_within(candidate, workspace_dir) and candidate.is_file():
            return candidate
        return None

    entry_v = entry_v or recorded_file("verilog")
    entry_def = entry_def or recorded_file("def")
    if entry_v is None and origin_dir.is_dir():
        for pattern in ("*.v.gz", "*.v"):
            matches = sorted(
                p
                for p in origin_dir.glob(pattern)
                if p.is_file() and not p.name.startswith("golden_")
            )
            if len(matches) == 1:
                entry_v = matches[0]
                break
    if entry_def is None and origin_dir.is_dir():
        for pattern in ("*.def.gz", "*.def"):
            matches = sorted(p for p in origin_dir.glob(pattern) if p.is_file())
            if len(matches) == 1:
                entry_def = matches[0]
                break
    return entry_v, entry_def


def _verify_hop_handoff(
    child_dir: Path,
    child_workspace: Any,
    child_provenance: Mapping[str, Any] | None,
    entry_step: str,
    parent_dir: Path,
    parent_steps: list[dict[str, Any]],
    design: str,
) -> tuple[bool, str]:
    pred_step = _predecessor_design_step(parent_steps, entry_step)
    if pred_step is None:
        return False, f"Ancestor has no completed design step before '{entry_step}'."

    child_v, child_def = _origin_entry_files(child_dir, child_workspace, child_provenance)
    recorded_inputs = (
        child_provenance.get("entry_inputs", {})
        if isinstance(child_provenance, Mapping)
        and isinstance(child_provenance.get("entry_inputs"), Mapping)
        else {}
    )
    parent_v = _step_output_verilog(parent_dir, parent_steps, pred_step, design)
    if child_v is None or parent_v is None:
        return (
            False,
            f"Cannot verify handoff netlist between '{entry_step}' and ancestor '{pred_step}'.",
        )
    child_v_digest = file_digest(child_v)
    parent_v_digest = file_digest(parent_v)
    if child_v_digest is None or parent_v_digest is None or child_v_digest[0] != parent_v_digest[0]:
        return (
            False,
            f"Entry netlist SHA-256 does not match ancestor step '{pred_step}' output.",
        )
    recorded_v_sha = (
        recorded_inputs.get("verilog", {}).get("sha256")
        if isinstance(recorded_inputs.get("verilog"), Mapping)
        else None
    )
    if isinstance(recorded_v_sha, str) and recorded_v_sha and child_v_digest[0] != recorded_v_sha:
        return False, "Entry netlist was modified after fork creation."

    needs_def = entry_step not in _NETLIST_ONLY_ENTRY_STEPS
    if needs_def or child_def is not None:
        parent_def = _step_output_def(parent_dir, parent_steps, pred_step, design)
        if child_def is None or parent_def is None:
            return (
                False,
                f"Cannot verify handoff DEF between '{entry_step}' and ancestor '{pred_step}'.",
            )
        child_def_digest = file_digest(child_def)
        parent_def_digest = file_digest(parent_def)
        if (
            child_def_digest is None
            or parent_def_digest is None
            or child_def_digest[0] != parent_def_digest[0]
        ):
            return (
                False,
                f"Entry DEF SHA-256 does not match ancestor step '{pred_step}' output.",
            )
        recorded_def_sha = (
            recorded_inputs.get("def", {}).get("sha256")
            if isinstance(recorded_inputs.get("def"), Mapping)
            else None
        )
        if (
            isinstance(recorded_def_sha, str)
            and recorded_def_sha
            and child_def_digest[0] != recorded_def_sha
        ):
            return False, "Entry DEF was modified after fork creation."
    return True, f"Verified SHA-256 handoff from ancestor step '{pred_step}'."


def _origin_rtl_for_workspace(workspace_dir: Path) -> Path | None:
    from chipcompiler.data import load_workspace

    origin_dir = workspace_dir / "origin"
    if not origin_dir.is_dir():
        return None
    with suppress(Exception):
        loaded = load_workspace(workspace_dir, read_only=True)
        if loaded is not None:
            return resolve_initial_rtl(
                getattr(loaded.design, "input_filelist", None),
                getattr(loaded.design, "origin_verilog", None),
                origin_dir,
            )
    return resolve_initial_rtl(None, None, origin_dir)


def _inherited_layout_issues(
    workspace: Any,
    provenance: Mapping[str, Any] | None,
    *,
    verified_digests: dict[Path, tuple[str, int]] | None = None,
) -> list[LineageIssue]:
    return [
        LineageIssue(
            code="inherited_layout_modified",
            title=f"Inherited {mismatch['role']} integrity",
            summary=mismatch["reason"],
            location=mismatch["path"],
            blocking=True,
        )
        for mismatch in verify_inherited_layout_integrity(
            workspace, provenance, verified_digests=verified_digests
        )
    ]


def resolve_signoff_lineage(
    workspace: Any,
    *,
    resolve_lineage: bool = True,
    workspace_id: str | None = None,
) -> SignoffLineageContext:
    """Classify signoff package scope and resolve hash-verified upstream lineage."""
    workspace_dir = Path(workspace.directory).resolve()
    steps = signoff_flow_steps(workspace_dir, workspace)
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

    if provenance and not has_synthesis and provenance.get("mode") == "continuation":
        provenance = bounded_origin(provenance) or provenance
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
        verified_digests: dict[Path, tuple[str, int]] = {}
        return SignoffLineageContext(
            package_scope="continued_from_step",
            workspace_id=workspace_id,
            source_workspace_id=source_id,
            branch_step=branch_step,
            resolve_lineage=resolve_lineage,
            lineage_chain=chain,
            inherited_steps=inherited_steps,
            issues=tuple(
                _inherited_layout_issues(workspace, provenance, verified_digests=verified_digests)
            ),
            verified_digests=verified_digests,
        )

    is_bounded_derived = not has_synthesis and (
        (isinstance(provenance, Mapping) and provenance.get("mode") == "bounded")
        or manifest_source_id is not None
    )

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


def _retained_step_dir(workspace_dir: Path, record: Mapping[str, Any]) -> Path | None:
    directory = record.get("directory")
    if not isinstance(directory, str) or not is_step_directory_name(directory):
        return None
    path = workspace_dir / directory
    return path if not path.is_symlink() and path.is_dir() else None


def _resolvable_state(name: str, state: str) -> bool:
    # Unfinished LEC is a blocking declaration, not an absent proof obligation.
    return state == StateEnum.Success.value or (name == _LEC and state != StateEnum.Skipped.value)


def _signoff_sources(
    workspace_dir: Path, step_set: set[str], inherited: Mapping[str, Any]
) -> Iterator[tuple[str, str, Path | None]]:
    """Yield missing ledger steps, their declared producer and any retained local copy."""
    for name in _RESOLVABLE_SIGNOFF_STEPS:
        if name in step_set:
            continue
        entry = inherited.get(name)
        if not isinstance(entry, Mapping):
            yield name, "", None
            continue
        state = str(entry.get("state", ""))
        if not _resolvable_state(name, state):
            continue
        producer = str(entry.get("source_workspace_id") or "")
        # Inherited LEC proofs are always verified against their producer's ledger
        # and inputs, never through an unpruned local directory copy.
        local = (
            _retained_step_dir(workspace_dir, entry)
            if name != _LEC and state == StateEnum.Success.value
            else None
        )
        yield name, producer, local


def _missing_upstream_physical_steps(step_set: set[str], entry_step: str) -> list[str]:
    canonical = _canonical_step_names()
    if entry_step in canonical:
        upstream = set(canonical[: canonical.index(entry_step)])
        return [s for s in _REQUIRED_PHYSICAL_SIGNOFF_STEPS if s not in step_set and s in upstream]
    return [s for s in _REQUIRED_PHYSICAL_SIGNOFF_STEPS if s not in step_set]


def _resolve_step_sources(
    workspace: Any,
    step_set: set[str],
    inherited_steps: Mapping[str, Any],
    parents: dict[str, tuple[Path, list[dict[str, Any]]]],
    project_dir: Path,
    manifest: Any,
    entry_step: str,
    design: str,
    issues: list[LineageIssue],
    *,
    failed_steps: set[str] | None = None,
) -> dict[str, ResolvedLineageStep]:
    """Resolve evidence only after the physical handoff has been verified.

    An explicit producer owns its step exclusively. Only older provenance with
    no producer may search the physical chain, stopping at the first declaration.
    """
    workspace_dir = Path(workspace.directory).resolve()
    resolved: dict[str, ResolvedLineageStep] = {}
    source_id = next(iter(parents))
    # A verified parent can hold an older producer's step locally in its ledger
    # even when its own handoff (e.g. a rerun of filler) differs from that producer's.
    local_owners = {
        (str(entry["source_workspace_id"]), step_name): parent_id
        for parent_id, (parent_root, parent_records) in parents.items()
        if (parent_prov := read_upstream_provenance(parent_root)) is not None
        and parent_prov.get("mode") in {"continuation", "bounded"}
        and isinstance(inherited := parent_prov.get("inherited_steps"), Mapping)
        for local_names in ({str(row.get("name", "")) for row in parent_records},)
        for step_name, entry in inherited.items()
        if step_name in local_names
        and isinstance(entry, Mapping)
        and entry.get("source_workspace_id")
    }
    pending: dict[tuple[str, str], list[str]] = {}
    success = StateEnum.Success.value
    for name, producer, local in _signoff_sources(workspace_dir, step_set, inherited_steps):
        if local is not None:
            resolved[name] = ResolvedLineageStep(
                name, producer or source_id, workspace_dir, local, success
            )
            continue
        if producer:
            owner = (
                producer if producer in parents else local_owners.get((producer, name), producer)
            )
            pending.setdefault((producer, owner), []).append(name)
            continue
        for parent_id, (root, records) in parents.items():
            row = next((r for r in records if r.get("name") == name), None)
            if row is None:
                continue
            state = str(row.get("state", ""))
            if _resolvable_state(name, state):
                directory = StepDirectories.from_records(root, records).path(name)
                resolved[name] = ResolvedLineageStep(name, parent_id, root, directory, state)
            break

    for (producer, owner), names in pending.items():
        if owner in parents:
            root, records = parents[owner]
        else:
            root = _resolve_ancestor_dir(project_dir, manifest, producer, None)
            if root is None:
                issues.append(
                    LineageIssue(
                        "lineage_ancestor_missing",
                        "Upstream producer missing",
                        f"Cannot read {', '.join(names)} from producer '{producer}'.",
                        producer,
                    )
                )
                if failed_steps is not None:
                    failed_steps.update(names)
                continue
            records = signoff_flow_steps(root)
            if _predecessor_design_step(records, entry_step) is not None:
                # A continuation may name the original physical producer. Its
                # handoff is the completed design output, not its input RTL.
                verified, reason = _verify_hop_handoff(
                    workspace_dir, workspace, None, entry_step, root, records, design
                )
            else:
                # An analysis-only producer must have received the same handoff.
                verified, reason = _verify_hop_handoff(
                    root,
                    None,
                    read_upstream_provenance(root),
                    entry_step,
                    *parents[source_id],
                    design,
                )
            if not verified:
                issues.append(
                    LineageIssue(
                        "lineage_digest_mismatch",
                        "Upstream producer hash mismatch",
                        f"Handoff for producer '{producer}' failed verification: {reason}",
                        producer,
                    )
                )
                if failed_steps is not None:
                    failed_steps.update(names)
                continue
        by_name = {row.get("name"): row for row in records}
        for name in names:
            row = by_name.get(name, {})
            inherited_entry = inherited_steps[name]
            state = str(inherited_entry.get("state", ""))
            if state != success and row:
                # A later successful rerun cannot upgrade the state frozen at fork time.
                directory = StepDirectories.from_records(root, records).path(name)
                resolved[name] = ResolvedLineageStep(name, producer, root, directory, state)
                continue
            directory = _retained_step_dir(root, row)
            if row.get("state") != success or directory is None:
                issues.append(
                    LineageIssue(
                        "lineage_ancestor_missing",
                        "Upstream step unavailable",
                        f"Producer '{producer}' has no successful {name} directory.",
                        producer,
                    )
                )
                if failed_steps is not None:
                    failed_steps.add(name)
                continue
            expected_attempt_id = inherited_entry.get("attempt_id")
            if (
                isinstance(expected_attempt_id, str)
                and expected_attempt_id
                and _accepted_attempt_id(directory) != expected_attempt_id
            ):
                issues.append(
                    LineageIssue(
                        "lineage_digest_mismatch",
                        "Upstream step attempt mismatch",
                        f"Producer '{producer}' has a different accepted attempt for {name}.",
                        producer,
                    )
                )
                if failed_steps is not None:
                    failed_steps.add(name)
                continue
            resolved[name] = ResolvedLineageStep(name, producer, root, directory, success)
    return resolved


def _resolve_bounded_lineage(
    *,
    workspace: Any,
    workspace_dir: Path,
    workspace_id: str,
    design: str,
    step_names: list[str],
    step_set: set[str],
    provenance: Mapping[str, Any] | None,
    manifest: Any,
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
    missing_physical = [s for s in _REQUIRED_PHYSICAL_SIGNOFF_STEPS if s not in step_set]
    has_origin_def = bool(getattr(getattr(workspace, "design", None), "origin_def", None))

    verified_digests: dict[Path, tuple[str, int]] = {}
    issues = _inherited_layout_issues(workspace, provenance, verified_digests=verified_digests)
    if not resolve_lineage or not source_id:
        fallback_scope = "def_handoff" if has_origin_def else "post_synthesis_handoff"
        return SignoffLineageContext(
            package_scope=fallback_scope,
            workspace_id=workspace_id,
            source_workspace_id=source_id,
            branch_step=branch_step,
            resolve_lineage=resolve_lineage,
            inherited_steps=inherited_steps,
            lec_ownership_unresolved=_LEC not in step_set,
            issues=tuple(issues),
            verified_digests=verified_digests,
        )

    project_dir = (
        Path(manifest.project_dir).resolve() if manifest is not None else workspace_dir.parent
    )
    parents: dict[str, tuple[Path, list[dict[str, Any]]]] = {}
    resolved_origin_rtl: Path | None = None
    resolved_origin_ws: str | None = None
    resolved_syn_v: Path | None = None
    resolved_syn_ws: str | None = None
    chain: list[dict[str, str]] = []

    visited: set[str] = {workspace_id}
    cur_dir = workspace_dir
    cur_ws: Any = workspace
    cur_prov = provenance
    entry_step = step_names[0] if step_names else (branch_step or "")
    cur_entry_step = entry_step
    next_parent_id: str | None = source_id
    next_branch_step = branch_step or cur_entry_step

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

        parent_steps = signoff_flow_steps(parent_dir)
        verified, reason = _verify_hop_handoff(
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
        parent_stub = type("_Ws", (), {"directory": parent_dir})()
        parent_mismatches = verify_inherited_layout_integrity(
            parent_stub, parent_prov, verified_digests=verified_digests
        )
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

        parents[next_parent_id] = parent_dir, parent_steps
        if any(row.get("name") == StepEnum.SYNTHESIS.value for row in parent_steps):
            syn_v = _step_output_verilog(parent_dir, parent_steps, StepEnum.SYNTHESIS.value, design)
            if syn_v is not None and syn_v.is_file():
                resolved_syn_v = syn_v
                resolved_syn_ws = next_parent_id
            orig_rtl = _origin_rtl_for_workspace(parent_dir)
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

    resolved_steps = {}
    failed_steps: set[str] = set()
    scope = "bounded_with_lineage"
    if parents:
        resolved_steps = _resolve_step_sources(
            workspace,
            step_set,
            inherited_steps,
            parents,
            project_dir,
            manifest,
            entry_step,
            design,
            issues,
            failed_steps=failed_steps,
        )
    blocking = any(issue.blocking for issue in issues)
    if parents:
        for step in _missing_upstream_physical_steps(step_set, entry_step):
            if step not in resolved_steps and step not in failed_steps:
                issues.append(
                    LineageIssue(
                        code=f"lineage_missing_{step}",
                        title=f"Missing upstream {step} step",
                        summary=(
                            f"No completed required '{step}' step in the verified ancestor chain."
                        ),
                        location=f"{source_id}/home/flow.json" if source_id else "home/flow.json",
                        blocking=True,
                    )
                )
    if not parents and not missing_physical and not blocking:
        scope = "def_handoff" if has_origin_def else "post_synthesis_handoff"

    return SignoffLineageContext(
        package_scope=scope,
        workspace_id=workspace_id,
        source_workspace_id=source_id,
        branch_step=branch_step,
        resolve_lineage=resolve_lineage,
        lineage_chain=tuple(chain),
        inherited_steps=inherited_steps,
        resolved_steps=resolved_steps,
        lec_ownership_unresolved=_LEC not in step_set and _LEC not in resolved_steps and blocking,
        resolved_origin_rtl=resolved_origin_rtl,
        resolved_origin_workspace_id=resolved_origin_ws,
        resolved_synthesis_verilog=resolved_syn_v,
        resolved_synthesis_workspace_id=resolved_syn_ws,
        issues=tuple(issues),
        verified_digests=verified_digests,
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
                inherited = prov.get("inherited_steps")
                if isinstance(inherited, Mapping):
                    local_steps = {str(row.get("name")) for row in signoff_flow_steps(ws_dir)}
                    referenced.update(
                        producer
                        for _, producer, local in _signoff_sources(ws_dir, local_steps, inherited)
                        if producer and local is None
                    )
                if workspace_id in referenced:
                    dependents.append(candidate_id)
                continue
            source_id, _branch_step = _manifest_branch_info(entry)
            if source_id != workspace_id:
                continue
            steps = signoff_flow_steps(ws_dir)
            step_names = {str(s.get("name", "")) for s in steps if s.get("name")}
            if step_names and StepEnum.SYNTHESIS.value not in step_names:
                dependents.append(candidate_id)
        return sorted(dependents)
    return []


def resolve_step_dir(
    directories: StepDirectories,
    lineage: SignoffLineageContext,
    step_name: str,
) -> tuple[Path | None, str | None, bool]:
    """Only a local ledger row or verified ancestor can supply a step directory."""
    if step_name in directories.by_step:
        inherited_entry = lineage.inherited_steps.get(step_name)
        if isinstance(inherited_entry, Mapping):
            origin_ws = (
                str(inherited_entry.get("source_workspace_id") or "") or lineage.source_workspace_id
            )
            return directories.path(step_name), origin_ws, True
        return directories.path(step_name), None, False
    resolved = lineage.resolved_steps.get(step_name)
    if resolved is not None:
        return resolved.step_dir, resolved.workspace_id, True
    return None, None, False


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
) -> tuple[list[dict[str, Any]], set[str]]:
    """Build checklist items from verified lineage steps, scope, and integrity checks."""
    from chipcompiler.engine.signoff.lec_evidence import evaluate_post_route_lec
    from chipcompiler.tools.ecc.signoff_checklist import (
        _item,
        _lec_result_items,
        _quality_gate_items_from_summary,
    )

    items: list[dict[str, Any]] = []
    resolved_names: set[str] = set()
    if lineage.lec_ownership_unresolved:
        items.extend(_lec_result_items(_LEC, "unavailable", None))
    for step_name, resolved in sorted(lineage.resolved_steps.items()):
        resolved_names.add(step_name)
        if step_name == _LEC:
            lec = evaluate_post_route_lec(workspace.directory, workspace=workspace, lineage=lineage)
            lec_items = _lec_result_items(step_name, lec.status, lec.source)
            items.extend(_tag_inherited_item(entry, resolved.workspace_id) for entry in lec_items)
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
                backfilled = _quality_gate_items_from_summary(
                    ancestor_proxy,
                    step_name,
                    resolved.step_dir,
                    resolved.step_dir / "analysis" / QOR_SUMMARY_FILENAME,
                    gate_ids=qor_step_gate_ids[step_name],
                )
                items.extend(
                    _tag_inherited_item(entry, resolved.workspace_id) for entry in backfilled
                )

        if step_name in _REQUIRED_PHYSICAL_SIGNOFF_STEPS or step_name == _LEC:
            items.append(
                _item(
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
            _item(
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
            _item(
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
