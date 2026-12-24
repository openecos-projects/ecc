"""Resolve and verify the tapeout GDS shared by signoff gates and packaging."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from chipcompiler.data import (
    POST_HARDEN_GDS_STEPS,
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    StateEnum,
    StepEnum,
    Workspace,
)
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.handshake import HandshakeError, ResponseStatus, load_response
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.workspace.config import load_workspace_config
from chipcompiler.engine.signoff.lineage import SignoffLineageContext, resolve_step_dir
from chipcompiler.tools.ecc.gds_merge import verify_gds_merge_metadata
from chipcompiler.utility import JsonReadError, file_digest, json_read, json_read_strict
from chipcompiler.utility.path import path_is_within

_GdsStatus = Literal["available", "missing", "invalid"]
_LAYOUT_ISSUES = {
    "inherited_layout_modified",
    "lineage_digest_mismatch",
    "lineage_ancestor_missing",
}


@dataclass(frozen=True, slots=True)
class FinalGdsVerdict:
    status: _GdsStatus
    source_step: str
    step_directory: str
    path: Path | None
    display_path: str
    source_workspace_id: str | None
    inherited: bool
    attempt_id: str | None
    bytes: int | None
    sha256: str | None
    reason: str
    summary: str


def _gds_path(step_dir: Path, step: str, design: str) -> Path | None:
    if step in POST_HARDEN_GDS_STEPS:
        metadata = step_dir / "feature" / f"{step}.step.json"
        if metadata.exists() or metadata.is_symlink():
            document = json_read_strict(metadata)
            if not isinstance(document, dict):
                raise JsonReadError("Expected a step summary object")
            if "output_gds" in document:
                output = document["output_gds"]
                if (
                    not isinstance(output, str)
                    or "\x00" in output
                    or Path(output).suffix.lower() != ".gds"
                ):
                    raise JsonReadError("Invalid output_gds")
                return step_dir / output
    output_dir = step_dir / "output"
    if design:
        return output_dir / f"{design}_{step}.gds"
    matches = [path for path in output_dir.glob(f"*_{step}.gds") if path.is_file()]
    return matches[0] if len(matches) == 1 else None


def _checklist_failed(step_dir: Path, step: str) -> bool:
    items = json_read(step_dir / CHECKLIST_FILENAME).get("checklist")
    return isinstance(items, list) and any(
        isinstance(item, dict)
        and item.get("id") == f"artifact.{step}.gds"
        and (item.get("state") == CheckState.FAILED or item.get("blocked") is True)
        for item in items
    )


def evaluate_final_gds(
    workspace_dir: Path,
    *,
    flow_steps: Sequence[Mapping[str, Any]],
    design: str = "",
    lineage: SignoffLineageContext | None = None,
    step_directories: StepDirectories | None = None,
) -> FinalGdsVerdict:
    """Select the last enabled local GDS producer, never the last successful one."""
    directories = step_directories or StepDirectories.from_records(workspace_dir, flow_steps)
    steps = {step["name"]: step for step in flow_steps if isinstance(step.get("name"), str)}
    source = next(
        (
            name
            for name in reversed(POST_HARDEN_GDS_STEPS)
            if name in steps and steps[name].get("state") != StateEnum.Skipped.value
        ),
        StepEnum.FILLER.value,
    )
    # Continuation outputs have inherited provenance but live in the local workspace.
    # Only a bounded handoff (no local filler row) changes the containment root.
    resolved = lineage.resolved_steps.get(source) if lineage and source not in steps else None
    owner = resolved.workspace_dir if resolved else workspace_dir
    prefix = f"{resolved.workspace_id}/" if resolved else ""
    state = resolved.state if resolved else steps.get(source, {}).get("state")
    if lineage:
        step_dir, source_id, inherited = resolve_step_dir(directories, lineage, source)
    else:
        step_dir, source_id, inherited = directories.path(source), None, False
    path: Path | None = None
    step_directory = step_dir.name if step_dir else source
    display_path = prefix + step_directory
    attempt_id: str | None = None
    digest: tuple[str, int] | None = None

    def verdict(status: _GdsStatus, reason: str, summary: str) -> FinalGdsVerdict:
        return FinalGdsVerdict(
            status=status,
            source_step=source,
            step_directory=step_directory,
            path=path,
            display_path=display_path,
            source_workspace_id=source_id,
            inherited=inherited,
            attempt_id=attempt_id,
            bytes=digest[1] if digest else None,
            sha256=digest[0] if digest else None,
            reason=reason,
            summary=summary,
        )

    if source == StepEnum.FILLER.value and lineage:
        for issue in lineage.issues:
            if issue.blocking and issue.code in _LAYOUT_ISSUES:
                return verdict("invalid", "final_gds_lineage_invalid", issue.summary)
    if step_dir is None or state != StateEnum.Success.value:
        return verdict(
            "missing",
            "final_gds_step_not_complete",
            f"Final GDS step {source} is {state or 'missing'}.",
        )

    design = design or steps.get(source, {}).get("design", "")
    if not design:
        try:
            design = load_workspace_config(workspace_dir).get("design", "")
        except (OSError, ValueError):
            design = ""
    try:
        candidate = _gds_path(step_dir, source, design)
    except (JsonReadError, OSError):
        return verdict("invalid", "final_gds_metadata_invalid", f"Invalid {source} GDS summary.")
    if candidate is None:
        return verdict("missing", "artifact_unavailable", f"No unique GDS for {source}.")
    if candidate.is_symlink() or not path_is_within(candidate, owner):
        return verdict(
            "invalid",
            "artifact_outside_workspace",
            "Final GDS is outside its workspace or a symlink.",
        )
    output_dir = step_dir / "output"
    if (
        step_dir.is_symlink()
        or output_dir.is_symlink()
        or not path_is_within(candidate, output_dir)
    ):
        return verdict(
            "invalid",
            "final_gds_metadata_invalid",
            f"Final GDS for {source} must reside in {source}'s output directory.",
        )
    path = candidate
    display_path = prefix + path.resolve().relative_to(owner.resolve()).as_posix()
    if path.is_file():
        digest = lineage.verified_digests.get(path) if lineage else None
        digest = digest or file_digest(path)
    if not digest or not digest[1]:
        return verdict("missing", "artifact_unavailable", f"Missing or empty GDS for {source}.")

    try:
        response = load_response(step_dir)
    except (HandshakeError, OSError, UnicodeError):
        return verdict("invalid", "final_gds_receipt_invalid", f"Unreadable {source} receipt.")
    if response is not None:
        if response.status is not ResponseStatus.SUCCESS:
            return verdict(
                "invalid", "final_gds_receipt_invalid", f"Unsuccessful {source} receipt."
            )
        attempt_id = response.attempt_id
    merge = verify_gds_merge_metadata(path, current_sha256=digest[0])
    if merge.status in {"mismatched", "unreadable"}:
        return verdict(
            "invalid", "final_gds_digest_mismatch", f"Final GDS merge metadata is {merge.status}."
        )
    if source in POST_HARDEN_GDS_STEPS and _checklist_failed(step_dir, source):
        return verdict(
            "invalid", "final_gds_checklist_failed", f"The {source} GDS checklist failed."
        )
    return verdict("available", "artifact_available", f"Final GDS from {source} is available.")


def final_gds_checklist_items(
    workspace: Workspace,
    directories: StepDirectories,
    lineage: SignoffLineageContext,
    final_gds: FinalGdsVerdict | None,
) -> list[dict]:
    """Do not require tapeout evidence of flows outside the physical signoff range."""
    relevant = {StepEnum.FILLER.value, StepEnum.HARDEN.value, *POST_HARDEN_GDS_STEPS}
    if (
        relevant.isdisjoint(directories.by_step)
        and StepEnum.FILLER.value not in lineage.resolved_steps
    ):
        return []
    verdict = final_gds or evaluate_final_gds(
        directories.root,
        flow_steps=workspace.flow.steps(),
        design=getattr(getattr(workspace, "design", None), "name", ""),
        lineage=lineage,
        step_directories=directories,
    )
    if verdict.status == "available":
        return []
    return [
        ChecklistItem(
            id="artifact.final.gds",
            step=verdict.source_step,
            category="artifact",
            owner=CheckOwner.CHECKLIST,
            policy=CheckPolicy.BLOCK,
            state=CheckState.FAILED,
            title="Final GDS",
            summary=verdict.summary,
            source={"kind": "output", "path": verdict.display_path, "reason": verdict.reason},
        ).to_record()
    ]
