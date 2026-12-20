"""Public dataclasses and constants for the signoff package collector."""

from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.data.types import StepEnum

CHECKER_METRICS = {
    "drc": ("drc_count",),
    "antenna_check": (
        "antenna_violation_count",
        "antenna_signal_net_count",
        "antenna_gate_pin_count",
    ),
    "emir": ("emir_ir_drop_ratio", "emir_em_violation_count"),
    "power_analysis": ("power_analysis_dynamic_uw", "power_analysis_leakage_uw"),
    "lvs": ("lvs_count",),
    "sta": ("sta_setup_violation_count", "sta_hold_violation_count"),
}

CLOSURE_GATES = {
    "drc_count": "qor.drc.clean",
    "lvs_count": "qor.lvs.clean",
    "sta_setup_violation_count": "qor.sta.setup_closed",
    "sta_hold_violation_count": "qor.sta.hold_closed",
}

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
class WorkspaceFreshness:
    stale_steps: tuple[str, ...]
    earliest_step: str | None

    @property
    def rerun_cmd(self) -> str | None:
        return f"ecc run --from {self.earliest_step}" if self.earliest_step else None


@dataclass(frozen=True)
class SignoffPackageIssue:
    kind: str
    label: str
    location: str
    reason: str
    required: bool
    destination: str
