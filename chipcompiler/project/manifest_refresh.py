#!/usr/bin/env python

"""Derive schema-v1 fields during idempotent workspace registration.

Re-registration aligns the declared range and legacy status with directory
facts. Runs and refreshes do not maintain these fields. Lineage, identity,
and declared policy (``skip_steps``) are never rewritten here.

Like manifest.py/manifest_write.py this module sits on the CLI startup
path: keep module-level imports cheap — chipcompiler.data and the CLI
inspection helpers are imported inside function bodies.
"""

from copy import deepcopy
from pathlib import Path

from chipcompiler.project.manifest import PRESET_MANIFEST_RANGE

DERIVED_FIELDS = ("start_step", "end_step", "status")


def flow_range_from_ledger(flow_data: dict | str | None) -> tuple[str, str] | None:
    """(start, end) step names of a parsed flow.json ledger."""
    if not isinstance(flow_data, dict):
        return None
    names: list[str] = []
    for step in flow_data.get("steps", []):
        if isinstance(step, dict) and isinstance(name := step.get("name"), str):
            names.append(name)
    if not names:
        return None
    return names[0], names[-1]


_LEDGER_TO_MANIFEST_STATUS = {
    "success": "success",
    "failed": "failed",
    "ongoing": "running",
    "partial": "in_progress",
}


def manifest_status_of(flow_data: object) -> str:
    """Manifest status for a parsed flow.json ledger.

    Terminal run results surface verbatim; an in-flight ledger is
    ``running`` and a mixed success/unstarted one ``in_progress``. A fresh
    ledger, a missing file, or a corrupt file is a workspace without a
    completed run: ``not_started``.
    """
    if isinstance(flow_data, dict):
        from chipcompiler.project.workspace_state import compute_flow_run_status

        return _LEDGER_TO_MANIFEST_STATUS.get(compute_flow_run_status(flow_data), "not_started")
    return "not_started"


def derive_workspace_fields(workspace_dir: str | Path) -> dict:
    """Directory-derived manifest fields for one workspace.

    Unreadable sources degrade instead of failing: a missing ledger derives
    the default range and ``not_started``.
    """
    from chipcompiler.cli.inspection.discovery import read_flow_json

    flow_data = read_flow_json(str(workspace_dir))
    start_step, end_step = flow_range_from_ledger(flow_data) or PRESET_MANIFEST_RANGE["rtl2gds"]
    return {
        "start_step": start_step,
        "end_step": end_step,
        "status": manifest_status_of(flow_data),
    }


def apply_derived_fields(entry: dict, derived: dict) -> bool:
    """Patch a manifest entry's derived fields in place; True when changed.

    Archived entries are frozen: archive/restore is owned by the archive
    mutation, not by directory facts.
    """
    if entry.get("status") == "archived":
        return False
    changed = False
    for key in DERIVED_FIELDS:
        if key in derived and entry.get(key) != derived[key]:
            entry[key] = deepcopy(derived[key])
            changed = True
    return changed
