"""Project handshake staleness onto the steps used by a signoff package."""

import shlex
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data import (
    ADVISORY_FLOW_STEPS,
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    StepEnum,
)
from chipcompiler.data.handshake import RSP_FILE
from chipcompiler.data.handshake.stale import stale_steps
from chipcompiler.data.step import StepDirectories, recorded_step_directory
from chipcompiler.data.types import AnalysisData
from chipcompiler.engine.signoff.lineage import SignoffLineageContext, signoff_flow_steps
from chipcompiler.engine.signoff.parasitics import RcxHandoff, verify_rcx_handoff
from chipcompiler.utility import JsonObject


@dataclass(frozen=True, slots=True)
class FreshnessFinding:
    step: str
    step_directory: str
    blocking: bool
    earliest_breakpoints: tuple[str, ...]
    stale_from: tuple[str, ...]
    workspace_id: str | None = None
    recovery_cmd: str = ""
    handoff: RcxHandoff | None = None

    @property
    def source(self) -> dict[str, str]:
        if self.handoff:
            return {"kind": "lineage", "path": self.handoff.supplier}
        path = f"{self.step_directory}/{RSP_FILE}"
        return {
            "kind": "receipt",
            "path": f"{self.workspace_id}/{path}" if self.workspace_id else path,
        }

    @property
    def summary(self) -> str:
        owner = f"{self.workspace_id}/" if self.workspace_id else ""
        breakpoints = ", ".join(self.earliest_breakpoints)
        cause = f"{owner}{self.step} is stale. Earliest breakpoints: {breakpoints}."
        if self.handoff:
            reason = self.handoff.mismatch or "Accepted parasitics attempt is no longer current"
            return (
                f"{cause} {reason} at {self.handoff.supplier}. Restore the accepted RCX receipt "
                f"and SPEFs, or create a new bounded fork and run {self.recovery_cmd}"
            )
        return f"{cause} Restore the accepted upstream receipt or run {self.recovery_cmd}"


@dataclass(frozen=True, slots=True)
class SignoffFreshnessVerdict:
    findings_by_step: dict[str, FreshnessFinding]
    earliest_breakpoints: tuple[str, ...]
    affected_steps: tuple[str, ...]
    blocking_steps: tuple[str, ...]
    recovery_cmd: str

    @property
    def has_blocking_stale(self) -> bool:
        return bool(self.blocking_steps)


def _recovery_cmd(step: str, workspace_id: str | None) -> str:
    command = ["ecc", "run", "--from", step]
    if workspace_id:
        command.extend(("--workspace", workspace_id))
    return shlex.join(command)


def valid_step_records(records: Sequence[object]) -> Iterator[JsonObject]:
    """Skip unusable recovery rows without discarding the rest of the ledger."""
    for record in records:
        row = JsonObject(record)
        if not row.get_str("name"):
            continue
        try:
            directory = recorded_step_directory(row)
        except ValueError:
            continue
        if "\x00" not in directory:
            yield row


def _workspace_findings(
    root: Path,
    records: Sequence[object],
    workspace_id: str | None,
    selected: set[str],
    handoff: RcxHandoff | None,
) -> tuple[list[FreshnessFinding], tuple[str, ...]]:
    rows = {recorded_step_directory(row): row for row in valid_step_records(records)}
    names = {directory: row["name"] for directory, row in rows.items()}
    resolved_inputs = {}
    if handoff:
        resolved_inputs[AnalysisData.PARASITICS] = handoff.current
        names = {handoff.current.step_directory: StepEnum.RCX.value, **names}
    order = {directory: index for index, directory in enumerate(names)}

    def in_flow_order(directories: set[str]) -> tuple[str, ...]:
        ordered = sorted(directories, key=lambda d: (order.get(d, len(order)), d))
        return tuple(names.get(d, d) for d in ordered)

    # Attribute transitive findings to their original changed inputs *before*
    # filtering: a selected ancestor step can rely on an unselected stale step.
    roots: dict[str, set[str]] = {}
    breakpoints: set[str] = set()
    findings = []
    stale_by_dir = {
        step.step_directory: step
        for step in stale_steps(root, tuple(rows), resolved_inputs=resolved_inputs)
    }
    for directory, row in rows.items():
        name = names[directory]
        stale = stale_by_dir.get(directory)
        changed = [item.step_directory for item in stale.changed_inputs] if stale else []
        upstream_steps = stale.stale_upstream if stale else ()
        if handoff and handoff.invalidates(name, row.get("state")):
            changed.append(handoff.current.step_directory)
        if not changed and not upstream_steps:
            continue
        causes = set(changed)
        for upstream in upstream_steps:
            causes.update(roots[upstream])
        roots[directory] = causes
        if workspace_id is not None and name not in selected:
            continue
        breakpoints.update(causes)
        earliest = in_flow_order(causes)
        broken = handoff if StepEnum.RCX.value in earliest else None
        recovery_step = names[next(iter(rows))] if broken else earliest[0]
        findings.append(
            FreshnessFinding(
                step=name,
                step_directory=directory,
                blocking=name not in ADVISORY_FLOW_STEPS,
                earliest_breakpoints=earliest,
                stale_from=tuple(dict.fromkeys([*changed, *upstream_steps])),
                workspace_id=workspace_id,
                recovery_cmd=_recovery_cmd(recovery_step, workspace_id),
                handoff=broken,
            )
        )
    return findings, in_flow_order(breakpoints)


def evaluate_signoff_freshness(
    workspace_dir: Path,
    flow_steps: Sequence[object],
    *,
    lineage: SignoffLineageContext | None = None,
    declared_spef: Path | None = None,
) -> SignoffFreshnessVerdict:
    """Read each participating ledger once, oldest ancestor through local flow."""
    # Lineage resolution visits the nearest parent first, then its ancestors.
    sources: dict[tuple[Path, str | None], set[str]] = {(workspace_dir, None): set()}
    handoff = None
    if lineage:
        if rcx := lineage.resolved_steps.get(StepEnum.RCX.value):
            directories = StepDirectories.from_records(
                workspace_dir, valid_step_records(flow_steps)
            )
            handoff = verify_rcx_handoff(
                directories.path(StepEnum.RCX.value), rcx, declared_spef=declared_spef
            )
        for name, resolved in lineage.resolved_steps.items():
            key = (resolved.workspace_dir, resolved.workspace_id)
            sources.setdefault(key, set()).add(name)

    findings: dict[str, FreshnessFinding] = {}
    breakpoints: list[str] = []
    commands = []
    for (root, owner), selected in reversed(sources.items()):
        records = flow_steps if owner is None else signoff_flow_steps(root)
        rows, earliest = _workspace_findings(
            root, records, owner, selected, handoff if owner is None else None
        )
        findings.update((row.step, row) for row in rows)
        if earliest:
            breakpoints.extend(earliest)
            commands.append(
                next(row.recovery_cmd for row in rows if row.earliest_breakpoints[0] == earliest[0])
            )
    return SignoffFreshnessVerdict(
        findings_by_step=findings,
        earliest_breakpoints=tuple(dict.fromkeys(breakpoints)),
        affected_steps=tuple(findings),
        blocking_steps=tuple(name for name, row in findings.items() if row.blocking),
        recovery_cmd=" && ".join(commands),
    )


def freshness_checklist_items(verdict: SignoffFreshnessVerdict) -> list[dict]:
    items = []
    for finding in verdict.findings_by_step.values():
        source = finding.source
        items.append(
            ChecklistItem(
                id=f"freshness.{finding.step}.stale",
                step=finding.step,
                category="freshness",
                owner=CheckOwner.CHECKLIST,
                policy=CheckPolicy.BLOCK if finding.blocking else CheckPolicy.WARN,
                state=CheckState.FAILED if finding.blocking else CheckState.WARNING,
                title=f"{finding.step} input freshness",
                summary=f"Affected steps: {', '.join(verdict.affected_steps)}. {finding.summary}",
                source=source,
                evidence=[{**source, "stale_from": list(finding.stale_from)}],
            ).to_record()
        )
    return items
