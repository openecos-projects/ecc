"""Public dataclasses and constants for the signoff package collector."""

from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.analysis.signoff.readiness import CHECKER_METRICS as CHECKER_METRICS
from chipcompiler.analysis.signoff.readiness import CLOSURE_GATES as CLOSURE_GATES
from chipcompiler.data.signoff.models import WorkspaceFreshness as WorkspaceFreshness
from chipcompiler.data.types import StepEnum

SIGNOFF_REQUIRED_QOR_STEPS = {
    StepEnum.HARDEN.value,
    StepEnum.RCX.value,
    StepEnum.STA.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.FILLER.value,
    StepEnum.ROUTING.value,
}


@dataclass(frozen=True)
class SignoffPackageOptions:
    output_dir: str | None = None
    archive: bool = True
    include_debug: bool = False
    allow_incomplete: bool = False
    materialize: bool = True
    refresh_analysis: bool = False
    resolve_lineage: bool = True


@dataclass
class SignoffPackageResult:
    ok: bool
    package_dir: str
    archive_path: str | None = None
    manifest_path: str | None = None
    summary_path: str | None = None
    copied: list[dict] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)
    missing_optional: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    issues: list["SignoffPackageIssue"] = field(default_factory=list)
    checklist: dict = field(default_factory=dict)


@dataclass(frozen=True)
class FinalGdsResult:
    source_step: str
    path: Path
    workspace_dir: Path
    workspace_id: str | None
    inherited: bool
    status: str
    reason: str


@dataclass(frozen=True)
class SignoffPackageIssue:
    kind: str
    label: str
    location: str
    reason: str
    required: bool
    destination: str
