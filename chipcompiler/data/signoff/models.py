"""Hash-verified signoff steps, scope and provenance diagnostics."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chipcompiler.data.step import STEP_TOOLS
from chipcompiler.data.types import StepEnum

REQUIRED_PHYSICAL_SIGNOFF_STEPS = (
    StepEnum.ROUTING.value,
    StepEnum.FILLER.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.RCX.value,
    StepEnum.STA.value,
)


@dataclass(frozen=True)
class ResolvedLineageStep:
    """One upstream signoff step resolved from a hash-verified ancestor workspace."""

    step_name: str
    workspace_id: str
    workspace_dir: Path
    step_dir: Path
    state: str
    inherited: bool = True

    def checker_record(self) -> dict[str, str]:
        """A retained copy may have no row in the local bounded ledger."""
        return {
            "name": self.step_name,
            "state": self.state,
            "tool": STEP_TOOLS[self.step_name],
            "directory": self.step_dir.name,
        }


@dataclass(frozen=True)
class WorkspaceFreshness:
    stale_steps: tuple[str, ...]
    earliest_step: str | None

    @property
    def rerun_cmd(self) -> str | None:
        return f"ecc run --from {self.earliest_step}" if self.earliest_step else None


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
