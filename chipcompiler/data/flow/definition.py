"""Step, tool and state vocabulary and the canonical RTL-to-GDS chain."""

from enum import StrEnum
from typing import Final


class StepBaseEnum(StrEnum):
    """Memberless base of the flow step enums: shared behavior.

    Python forbids inheriting an Enum that has members, so shared step
    behavior lives on this base while the concrete members are split
    between :class:`StepEnum` (core chain steps) and
    :class:`SkippableStepEnum` (optional steps a project may exclude).
    """

    def is_skippable(self) -> bool:
        return False


class StepEnum(StepBaseEnum):
    """RTL2GDS flow step names (core chain steps)"""

    RTL2GDS = "rtl2gds"
    INIT = "init"
    SYNTHESIS = "synthesis"
    FLOORPLAN = "floorplan"  # shared floorplan configuration key, not a flow step
    PRE_FLOORPLAN = "pre_floorplan"
    MACRO_PLACEMENT = "macro_placement"
    POST_FLOORPLAN = "post_floorplan"
    PLACEMENT = "placement"
    CTS = "cts"
    ROUTING = "routing"
    FILLER = "filler"
    GDS = "gds"
    SIGNOFF = "signoff"
    STA = "sta"
    DRC = "drc"
    ANTENNA_CHECK = "antenna_check"
    LVS = "lvs"
    RCX = "rcx"
    POWER_ANALYSIS = "power_analysis"
    EMIR = "emir"
    ABSTRACT_LEF = "abstract_lef"
    HARDEN = "harden"
    DEFVIEW = "defview"
    #: Logic equivalence check. Not a chain step: a selection inserts it after
    #: a design-building step (``lec@cts``; ``[flow] insert_steps``).
    LEC = "lec"


class SkippableStepEnum(StepBaseEnum):
    """Optional flow steps a project may exclude from its ledger.

    These are check/optimization steps whose outputs downstream steps can
    do without.
    """

    POST_ROUTE_LEC = "post_route_lec"
    CHIP_FINISH = "chip_finish"
    DUMMY_FILL = "dummy_fill"
    GDS_DRC = "gds_drc"
    DENSITY_CHECK = "density_check"
    GDS_ANTENNA = "gds_antenna"
    GDS_LVS = "gds_lvs"

    def is_skippable(self) -> bool:
        return True


#: Steps retired when migrating from DreamPlace + Sizer to the 17-step PlaceOpt
#: chain, mapped to their replacement step for actionable error messages and
#: read-only inspection of historical workspaces.
RETIRED_STEP_MIGRATIONS: Final[dict[str, str]] = {
    "preplace": StepEnum.PLACEMENT.value,
    "diff_opt": StepEnum.PLACEMENT.value,
    "diff_sizing": StepEnum.PLACEMENT.value,
    "legalization": StepEnum.CTS.value,
    "timing_optimization": StepEnum.ROUTING.value,
}

RETIRED_FLOW_STEPS: Final[frozenset[str]] = frozenset(RETIRED_STEP_MIGRATIONS)

#: Legacy tool identifiers recognized only when reading historical workspaces.
LEGACY_TOOL_NAMES: Final[frozenset[str]] = frozenset({"dreamplace", "sizer"})

# All 17 active RTL2GDS steps run by default unless explicitly skipped.
DEFAULT_SKIP_STEPS: Final[tuple[str, ...]] = ()

#: The post-harden steps that write a new tapeout GDS, in chain order.
POST_HARDEN_GDS_STEPS: Final[tuple[str, ...]] = (
    SkippableStepEnum.CHIP_FINISH.value,
    SkippableStepEnum.DUMMY_FILL.value,
)

#: The post-harden KLayout finishing and signoff steps, in chain order. A flow
#: runs them only with ``[flow] klayout_signoff = true``.
POST_HARDEN_STEPS: Final[tuple[str, ...]] = (
    *POST_HARDEN_GDS_STEPS,
    SkippableStepEnum.GDS_DRC.value,
    SkippableStepEnum.DENSITY_CHECK.value,
    SkippableStepEnum.GDS_ANTENNA.value,
    SkippableStepEnum.GDS_LVS.value,
)

# Upper bound on independent analysis steps a run executes at once; the
# project ``[flow] max_parallel_steps`` key overrides it for a run.
DEFAULT_MAX_PARALLEL_STEPS: Final = 4


class ToolName(StrEnum):
    """Tool names a flow step (or the image backend) can bind to."""

    YOSYS = "yosys"
    ECC = "ecc"
    PLACEOPT = "placeopt"
    KEPLER_FORMAL = "kepler_formal"
    # Post-harden physical signoff/finishing tool and layout-image backend.
    KLAYOUT = "klayout"


class LECEngineEnum(StrEnum):
    """Engines that can own LEC steps (inserted ``lec@<step>`` and post_route_lec)."""

    KEPLER_FORMAL = "kepler_formal"

    @classmethod
    def from_value(cls, raw: object) -> "LECEngineEnum":
        """The LEC engine for a persisted/declared spelling.

        Anything but a member value raises ValueError listing the legal set.
        """
        if isinstance(raw, cls):
            return raw
        token = str(raw or "").strip()
        try:
            return cls(token)
        except ValueError:
            legal = ", ".join(sorted(member.value for member in cls))
            raise ValueError(f"unknown LEC engine: {raw!r}; available engines: {legal}") from None


# Tool identifiers that can own LEC steps. Every LEC-aware branch (input
# wiring, result checks, DB skips) matches this set instead of one literal.
LEC_STEP_TOOLS: Final = frozenset(member.value for member in LECEngineEnum)

DEFAULT_LEC_ENGINE: Final = LECEngineEnum.KEPLER_FORMAL


class StateEnum(StrEnum):
    """flow running state"""

    Invalid = "Invalid"  # ecc tools or config invalid
    Unstart = "Unstart"  # step unstart
    Success = "Success"  # step run success
    Ongoing = "Ongoing"  # step is running
    Pending = "Pending"  # step is pending
    Imcomplete = "Incomplete"  # step is failed
    Incomplete = "Incomplete"
    Skipped = "Skipped"  # step deliberately excluded from this flow
    # Ignored = "Ignored" # step result do not affect flow step


#: The canonical 17-step rtl2gds chain (+ 6 optional KLayout signoff steps) as
#: (step, tool); ``None`` takes the LEC engine.
#: Skip policies validate against this data, never a (patched) builder call.
_RTL2GDS_CHAIN: Final[tuple[tuple[StepBaseEnum, str | None], ...]] = (
    (StepEnum.SYNTHESIS, ToolName.YOSYS.value),
    (StepEnum.PRE_FLOORPLAN, ToolName.ECC.value),
    (StepEnum.MACRO_PLACEMENT, ToolName.ECC.value),
    (StepEnum.POST_FLOORPLAN, ToolName.ECC.value),
    (StepEnum.PLACEMENT, ToolName.PLACEOPT.value),
    (StepEnum.CTS, ToolName.PLACEOPT.value),
    (StepEnum.ROUTING, ToolName.PLACEOPT.value),
    (StepEnum.FILLER, ToolName.ECC.value),
    (StepEnum.LVS, ToolName.ECC.value),
    (StepEnum.DRC, ToolName.ECC.value),
    (StepEnum.ANTENNA_CHECK, ToolName.ECC.value),
    (SkippableStepEnum.POST_ROUTE_LEC, None),
    (StepEnum.RCX, ToolName.ECC.value),
    (StepEnum.STA, ToolName.ECC.value),
    (StepEnum.POWER_ANALYSIS, ToolName.ECC.value),
    (StepEnum.EMIR, ToolName.ECC.value),
    (StepEnum.HARDEN, ToolName.ECC.value),
    (SkippableStepEnum.CHIP_FINISH, ToolName.KLAYOUT.value),
    (SkippableStepEnum.DUMMY_FILL, ToolName.KLAYOUT.value),
    (SkippableStepEnum.GDS_DRC, ToolName.KLAYOUT.value),
    (SkippableStepEnum.DENSITY_CHECK, ToolName.KLAYOUT.value),
    (SkippableStepEnum.GDS_ANTENNA, ToolName.KLAYOUT.value),
    (SkippableStepEnum.GDS_LVS, ToolName.KLAYOUT.value),
)


def retired_step_migration_hint(step_name: str) -> str | None:
    """Return an actionable migration message if *step_name* was retired."""
    replacement = RETIRED_STEP_MIGRATIONS.get(step_name)
    if replacement is None:
        return None
    return (
        f"retired flow step {step_name!r} was folded into {replacement!r} in the "
        "17-step PlaceOpt flow; historical workspaces remain read-only, create a new "
        f"workspace and target {replacement!r} instead"
    )


def rtl2gds_step_names() -> tuple[str, ...]:
    """The canonical rtl2gds step names, in chain order, post-harden steps included."""
    return tuple(step.value for step, _tool in _RTL2GDS_CHAIN)


def _rtl2gds_chain(*, klayout_signoff: bool) -> tuple[tuple[StepBaseEnum, str | None], ...]:
    """The chain a run builds: it ends at ``harden`` unless KLayout signoff is on."""
    if klayout_signoff:
        return _RTL2GDS_CHAIN
    return tuple(entry for entry in _RTL2GDS_CHAIN if entry[0].value not in POST_HARDEN_STEPS)
