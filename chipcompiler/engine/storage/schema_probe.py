"""Pre-write read-only workspace Schema probe (FI-15 / ADR-D6).

Must execute BEFORE creating any lock files, logs, staging directories,
recovery cleanups, or workspace mutations. Emits ContractError (exit 23)
on unsupported historical Alpha workspace schemas while leaving the
directory tree 100% untouched.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.cli.core.version_info import WORKSPACE_SCHEMA_VERSION
from chipcompiler.diagnostics.model import ContractError

SUPPORTED_FLOW_SCHEMA_VERSIONS = frozenset({WORKSPACE_SCHEMA_VERSION})


@dataclass(frozen=True)
class SchemaProbeReport:
    compatible: bool
    detected_flow_schema: int | None
    has_legacy_state_json: bool
    has_legacy_runs_dir: bool
    reason: str | None = None


def probe_workspace_schema_readonly(
    project_dir: Path,
    workspace_dir: Path | None = None,
) -> SchemaProbeReport:
    """Pure read-only inspection of project/workspace schema compatibility.

    Performs zero filesystem writes, creates zero lock files, and never mutates
    existing files.
    """
    # Legacy runs/ layout from pre-Alpha workspaces
    if (project_dir / "runs").is_dir() and not (project_dir / "project.json").is_file():
        return SchemaProbeReport(
            compatible=False,
            detected_flow_schema=None,
            has_legacy_state_json=False,
            has_legacy_runs_dir=True,
            reason="Legacy runs/ project layout is incompatible with current ECC workspace schema.",
        )

    if workspace_dir is None or not workspace_dir.exists():
        return SchemaProbeReport(
            compatible=True,
            detected_flow_schema=None,
            has_legacy_state_json=False,
            has_legacy_runs_dir=False,
        )

    # Legacy state.json from pre-Alpha v1/v2 workspace
    if (workspace_dir / "state.json").is_file() and not (
        workspace_dir / "home" / "flow.json"
    ).is_file():
        return SchemaProbeReport(
            compatible=False,
            detected_flow_schema=1,
            has_legacy_state_json=True,
            has_legacy_runs_dir=False,
            reason=(
                "Legacy workspace state.json detected without canonical home/flow.json "
                "(schema_version=3)."
            ),
        )

    flow_path = workspace_dir / "home" / "flow.json"
    if flow_path.is_file():
        try:
            raw = json.loads(flow_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return SchemaProbeReport(
                compatible=False,
                detected_flow_schema=None,
                has_legacy_state_json=False,
                has_legacy_runs_dir=False,
                reason=f"Workspace home/flow.json is unreadable or corrupt: {exc}",
            )
        if not isinstance(raw, dict):
            return SchemaProbeReport(
                compatible=False,
                detected_flow_schema=None,
                has_legacy_state_json=False,
                has_legacy_runs_dir=False,
                reason="Workspace home/flow.json must be a JSON object.",
            )
        schema_ver = raw.get("schema_version")
        if not isinstance(schema_ver, int) or isinstance(schema_ver, bool):
            return SchemaProbeReport(
                compatible=False,
                detected_flow_schema=None,
                has_legacy_state_json=False,
                has_legacy_runs_dir=False,
                reason="Workspace home/flow.json is missing integer schema_version.",
            )
        if schema_ver not in SUPPORTED_FLOW_SCHEMA_VERSIONS:
            return SchemaProbeReport(
                compatible=False,
                detected_flow_schema=schema_ver,
                has_legacy_state_json=False,
                has_legacy_runs_dir=False,
                reason=(
                    f"Workspace schema_version={schema_ver} is incompatible with ECC "
                    f"(requires schema_version={WORKSPACE_SCHEMA_VERSION}); "
                    "recreate workspace from RTL/config."
                ),
            )
        return SchemaProbeReport(
            compatible=True,
            detected_flow_schema=schema_ver,
            has_legacy_state_json=False,
            has_legacy_runs_dir=False,
        )

    return SchemaProbeReport(
        compatible=True,
        detected_flow_schema=None,
        has_legacy_state_json=False,
        has_legacy_runs_dir=False,
    )


def assert_workspace_schema_compatible_readonly(
    project_dir: Path,
    workspace_dir: Path | None = None,
) -> SchemaProbeReport:
    """Raise ContractError (exit 23) before any writes if workspace schema is incompatible."""
    report = probe_workspace_schema_readonly(project_dir, workspace_dir)
    if not report.compatible:
        raise ContractError(
            "contract.workspace_schema_incompatible",
            report.reason or "Workspace schema is incompatible with this ECC version.",
            details={
                "detected_flow_schema": report.detected_flow_schema,
                "required_flow_schema": WORKSPACE_SCHEMA_VERSION,
                "has_legacy_state_json": report.has_legacy_state_json,
                "has_legacy_runs_dir": report.has_legacy_runs_dir,
            },
        )
    return report
