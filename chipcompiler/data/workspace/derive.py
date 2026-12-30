"""Plan a fork from one source ledger, including inputs outside a bounded range."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict

from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.policy import FlowInputResolver
from chipcompiler.data.step import StepDirectories, all_step_directories
from chipcompiler.data.types import (
    POST_HARDEN_STEPS,
    AnalysisData,
    DesignData,
    DesignState,
    StateEnum,
    StepEnum,
    flow_step_policy,
    inserted_step_kind,
)
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.range import bounded_indices

_Mode = Literal["full_reset", "continuation", "bounded"]
# Unlike design inputs and the golden netlist frozen in origin/, these inputs
# are read directly from their producer's directory at execution time.
RETAINED_ANALYSIS_PROVIDERS: dict[AnalysisData, str] = {
    AnalysisData.PARASITICS: StepEnum.RCX.value,
    AnalysisData.POWER: StepEnum.POWER_ANALYSIS.value,
}
_PROVIDERS: dict[DesignData, str] = {
    **RETAINED_ANALYSIS_PROVIDERS,
    DesignState.PDN: StepEnum.POST_FLOORPLAN.value,
}


class DeriveSummary(TypedDict):
    mode: _Mode
    preserved_steps: list[str]
    reset_steps: list[str]


@dataclass(frozen=True)
class DerivePlan:
    mode: _Mode
    preserved_steps: tuple[str, ...]
    reset_steps: tuple[str, ...]
    hardlink_dirs: frozenset[str]
    reset_dirs: frozenset[str]
    skip_dirs: frozenset[str]
    retained_dirs: frozenset[str]
    pruned_dirs: frozenset[str]

    def summary(self) -> DeriveSummary:
        return {
            "mode": self.mode,
            "preserved_steps": list(self.preserved_steps),
            "reset_steps": list(self.reset_steps),
        }


def use_bounded_derive(
    step_names: Sequence[str], through_step: str, *, bounded: bool | None
) -> bool:
    if not through_step:
        return False
    if bounded or through_step != StepEnum.HARDEN.value:
        return True
    terminal = next((n for n in reversed(step_names) if not inserted_step_kind(n)), None)
    return terminal != through_step


def _retained_dirs(
    target_names: Sequence[str],
    directories: StepDirectories,
    completed: set[str],
    inherited: Mapping[str, str],
) -> frozenset[str]:
    needed: set[DesignData] = set()
    provided: set[DesignData] = set()
    for name in target_names:
        policy = flow_step_policy(name)
        needed.update(policy.requires | policy.uses)
        provided.update(policy.provides)

    retained: set[str] = set()
    for item, provider in _PROVIDERS.items():
        if item not in needed or item in provided:
            continue
        if provider in directories.by_step:
            if provider in completed:
                retained.add(directories.name(provider))
        else:
            # A previous bounded fork may already have dropped the provider's row.
            directory = inherited.get(provider, directories.name(provider))
            if directory in directories.present and directory not in directories.recorded:
                retained.add(directory)
    return frozenset(retained)


def plan_derive(
    source: Path,
    records: Sequence[FlowStepEntry],
    *,
    reset_from_step: str,
    through_step: str,
    bounded: bool | None,
    prior_provenance: Mapping[str, Any] | None,
) -> DerivePlan:
    names = [r["name"] for r in records]
    mode: _Mode
    if use_bounded_derive(names, through_step, bounded=bounded):
        start, end = bounded_indices(names, reset_from_step, through_step)
        if names[start] in POST_HARDEN_STEPS:
            raise WorkspaceLifecycleError(
                "invalid_flow_range",
                f"{names[start]} requires an upstream GDS. Omit --to/--bounded to continue "
                "the existing flow, or start the bounded range at harden or earlier.",
            )
        mode = "bounded"
    else:
        if reset_from_step and reset_from_step not in names:
            raise WorkspaceLifecycleError(
                "flow_step_not_found", f"Flow Step not found: {reset_from_step}"
            )
        start = names.index(reset_from_step) if reset_from_step else 0
        end = len(names) - 1
        mode = "continuation" if start else "full_reset"

    directories = StepDirectories.from_records(source, records)
    inherited = {
        name: entry["directory"]
        for name, entry in (prior_provenance or {}).get("inherited_steps", {}).items()
        if entry.get("directory") in directories.present
        and entry["directory"] not in directories.recorded
    }
    completed = {r["name"] for r in records[:start] if r["state"] == StateEnum.Success.value}
    preserved = tuple(names[:start]) if mode == "continuation" else ()
    reset = tuple(names[start : end + 1])
    reset_dirs = frozenset(directories.name(name) for name in reset)
    retained = _retained_dirs((*preserved, *reset), directories, completed, inherited)
    # Legacy forks may lack provenance. A numeric prefix alone doesn't make
    # a user directory (e.g. 01_notes) an inherited step.
    known_step_dirs = set(all_step_directories())
    unrecorded = (known_step_dirs & directories.present) - set(directories.recorded)
    unrecorded.update(
        directory for base, directory in directories.inherited.items() if base in known_step_dirs
    )
    pruned = frozenset(inherited.values()).union(unrecorded) - retained
    hardlink = retained
    if mode == "bounded":
        # Keep entry inputs and filler digests available until provenance is sealed.
        freeze = {StepEnum.SYNTHESIS.value, StepEnum.FILLER.value}
        if start and (entry := FlowInputResolver(records).input_step_name(start)):
            freeze.add(entry)
        # Step-local golden overrides can name a different upstream producer.
        goldens = [
            source / path for row in records if (path := row.get("info", {}).get("golden_verilog"))
        ]
        hardlink |= frozenset(
            row["directory"]
            for row in records[:start]
            if row["name"] in freeze
            or any(path.is_relative_to(source / row["directory"]) for path in goldens)
        )
        pruned |= frozenset(directories.recorded) - reset_dirs - retained
    elif mode == "continuation":
        hardlink |= {"origin", *(directories.name(n) for n in completed)}

    return DerivePlan(
        mode=mode,
        preserved_steps=preserved,
        reset_steps=reset,
        hardlink_dirs=hardlink,
        reset_dirs=reset_dirs,
        skip_dirs=pruned - hardlink,
        retained_dirs=retained,
        pruned_dirs=pruned,
    )
