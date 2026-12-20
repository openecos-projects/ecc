"""Compatibility exports for the original Python API."""

from chipcompiler.analysis.diagnostics.causes import recognize_cause
from chipcompiler.analysis.diagnostics.evidence import checklist_items, item_blocked
from chipcompiler.analysis.diagnostics.failure import checklist_gate_failure
from chipcompiler.analysis.diagnostics.workspace import diagnose_workspace, load_json
from chipcompiler.compat.diagnostics import CommandContext, aggregate, workspace_check
from chipcompiler.data.flow.document import STEP_RESULTS_DIGEST_FIELD
from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.diagnostics.core.findings import finding
from chipcompiler.diagnostics.core.model import DiagnosticEvidence, DiagnosticRecord, make_action
from chipcompiler.diagnostics.core.parallel import checker_roots
from chipcompiler.diagnostics.core.ranking import rank_diagnostics
from chipcompiler.diagnostics.workflows.aggregate import (
    _enrich_unclassified,
    _gate_failure,
    _persisted,
    _prerequisite,
    _project_records,
    _summarize,
    project_diagnosis,
)
from chipcompiler.project.consistency import REFRESH_STAGING, find_inconsistencies
from chipcompiler.project.records.manifest import load_manifest
from chipcompiler.storage.ledger.results import apply_step_results
from chipcompiler.utility.tool_log import leveled_lines

__all__ = [
    "CommandContext",
    "DiagnosticEvidence",
    "DiagnosticRecord",
    "REFRESH_STAGING",
    "STEP_RESULTS_DIGEST_FIELD",
    "_enrich_unclassified",
    "_gate_failure",
    "_persisted",
    "_prerequisite",
    "_project_records",
    "_summarize",
    "aggregate",
    "apply_step_results",
    "checker_roots",
    "checklist_gate_failure",
    "checklist_items",
    "diagnose_workspace",
    "find_inconsistencies",
    "finding",
    "item_blocked",
    "leveled_lines",
    "load_json",
    "load_manifest",
    "make_action",
    "project_diagnosis",
    "rank_diagnostics",
    "recognize_cause",
    "recorded_step_directory",
    "workspace_check",
]
