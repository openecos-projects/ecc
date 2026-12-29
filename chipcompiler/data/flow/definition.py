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
    PREPLACE = "preplace"
    PLACEMENT = "placement"
    DIFF_SIZING = "diff_sizing"
    CTS = "cts"
    LEGALIZATION = "legalization"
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

    DIFF_OPT = "diff_opt"
    POST_ROUTE_LEC = "post_route_lec"
    TIMING_OPT = "timing_optimization"
    CHIP_FINISH = "chip_finish"
    DUMMY_FILL = "dummy_fill"
    GDS_DRC = "gds_drc"
    DENSITY_CHECK = "density_check"
    GDS_ANTENNA = "gds_antenna"
    GDS_LVS = "gds_lvs"

    def is_skippable(self) -> bool:
        return True


# New flows skip placement-parasitic diff_opt by default. An explicit skip
# list replaces this policy; existing ledgers are preserved.
DEFAULT_SKIP_STEPS: Final = (SkippableStepEnum.DIFF_OPT.value,)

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
    DREAMPLACE = "dreamplace"
    SIZER = "sizer"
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


#: The canonical rtl2gds chain as (step, tool); ``None`` takes the LEC engine.
#: Skip policies validate against this data, never a (patched) builder call.
_RTL2GDS_CHAIN: Final[tuple[tuple[StepBaseEnum, str | None], ...]] = (
    (StepEnum.SYNTHESIS, ToolName.YOSYS.value),
    (StepEnum.PRE_FLOORPLAN, ToolName.ECC.value),
    (StepEnum.MACRO_PLACEMENT, ToolName.ECC.value),
    (StepEnum.POST_FLOORPLAN, ToolName.ECC.value),
    (StepEnum.PREPLACE, ToolName.SIZER.value),
    (StepEnum.PLACEMENT, ToolName.DREAMPLACE.value),
    (SkippableStepEnum.DIFF_OPT, ToolName.DREAMPLACE.value),
    (StepEnum.DIFF_SIZING, ToolName.DREAMPLACE.value),
    (StepEnum.CTS, ToolName.ECC.value),
    (StepEnum.LEGALIZATION, ToolName.DREAMPLACE.value),
    (SkippableStepEnum.TIMING_OPT, ToolName.SIZER.value),
    (StepEnum.ROUTING, ToolName.ECC.value),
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


def rtl2gds_step_names() -> tuple[str, ...]:
    """The canonical rtl2gds step names, in chain order, post-harden steps included."""
    return tuple(step.value for step, _tool in _RTL2GDS_CHAIN)


def _rtl2gds_chain(*, klayout_signoff: bool) -> tuple[tuple[StepBaseEnum, str | None], ...]:
    """The chain a run builds: it ends at ``harden`` unless KLayout signoff is on."""
    if klayout_signoff:
        return _RTL2GDS_CHAIN
    return tuple(entry for entry in _RTL2GDS_CHAIN if entry[0].value not in POST_HARDEN_STEPS)
