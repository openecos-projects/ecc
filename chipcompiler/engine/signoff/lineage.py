"""Resolve additional package inputs from verified project ancestry."""

from collections.abc import Mapping
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

from chipcompiler.analysis.signoff.checklist import lineage_checklist_items as _lineage_items
from chipcompiler.data.artifacts.names import QOR_SUMMARY_FILENAME
from chipcompiler.data.signoff.models import (
    LineageIssue,
    ResolvedLineageStep,
    SignoffLineageContext,
)
from chipcompiler.data.step import StepDirectories
from chipcompiler.project.records.lineage import find_lineage_dependents, resolve_lineage_records
from chipcompiler.tools.ecc.signoff.lec import inherited_lec_items
from chipcompiler.utility.filelist import resolve_initial_rtl

__all__ = [
    "LineageIssue",
    "ResolvedLineageStep",
    "SignoffLineageContext",
    "find_lineage_dependents",
    "lineage_checklist_items",
    "resolve_signoff_lineage",
    "resolve_step_dir",
]


lineage_checklist_items = partial(
    _lineage_items, qor_summary_filename=QOR_SUMMARY_FILENAME, lec_items=inherited_lec_items
)


def _origin_rtl_for_workspace(workspace_dir: Path) -> Path | None:
    from chipcompiler.storage.workspace import load_workspace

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


def resolve_signoff_lineage(
    workspace: Any,
    *,
    resolve_lineage: bool = True,
    workspace_id: str | None = None,
) -> SignoffLineageContext:
    """Include the ancestor RTL needed when collecting a full package."""
    return resolve_lineage_records(
        workspace,
        resolve_lineage=resolve_lineage,
        workspace_id=workspace_id,
        origin_rtl=_origin_rtl_for_workspace,
    )


def resolve_step_dir(
    workspace_dir: Path,
    directories: StepDirectories,
    lineage: SignoffLineageContext,
    step_name: str,
    *,
    local_steps: set[str],
) -> tuple[Path, str | None, bool]:
    """Resolve *(step_dir, source_workspace_id, inherited)* for *step_name*."""
    if step_name in local_steps:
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
    return directories.path(step_name), None, False
