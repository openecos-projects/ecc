"""Flow step and state vocabulary: enums plus enum-only pure predicates.

Zero IO and zero chipcompiler-internal imports: this module is the
dependency-free root of the data layer's type vocabulary.
"""

from dataclasses import KW_ONLY, dataclass
from enum import StrEnum
from typing import Final


class FlowStepCategory(StrEnum):
    """Input chaining behavior for persisted flow steps."""

    PNR = "PNR"
    CHECKER = "CHECKER"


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


class FlowInputSource(StrEnum):
    """Where a step's declared input comes from when no explicit input is set."""

    #: The previous non-LEC, non-advisory step in ledger order.
    PREVIOUS = "previous"
    #: The step before the parallel checker batch anchored at ``filler``.
    CHECKER_BATCH = "checker_batch"
    #: The output of ``filler`` for physical signoff analyses.
    FILLER = "filler"
    #: The latest non-skipped, non-LEC, non-advisory PNR step before this step.
    LATEST_PNR = "latest_pnr"


class DesignState(StrEnum):
    """A milestone the design database has reached.

    Design states travel with the design: a step that changes the design passes
    on every state it received and adds the ones it provides.
    """

    RTL = "rtl"
    NETLIST = "netlist"
    FLOORPLAN = "floorplan"
    MACROS_PLACED = "macros_placed"
    PDN = "pdn"
    PLACED = "placed"
    CLOCK_TREE = "clock_tree"
    #: Owned by :class:`PlacementLegality`; never listed in ``provides``.
    LEGAL = "legal"
    ROUTED = "routed"
    FILLED = "filled"
    TAPEOUT_GDS = "tapeout_gds"
    CHIP_FINISHED = "chip_finished"
    DUMMY_FILLED = "dummy_filled"


class AnalysisData(StrEnum):
    """Data a step produces beside the design database.

    Once produced, it stays available to every later step in the flow.
    """

    GOLDEN_NETLIST = "golden_netlist"
    PARASITICS = "parasitics"
    POWER = "power"


DesignData = DesignState | AnalysisData


class PlacementLegality(StrEnum):
    """What a step does to the legality of the standard-cell placement."""

    #: Does not move, resize or insert placed cells.
    UNCHANGED = "unchanged"
    #: Moves, resizes or inserts cells without legalizing them; a legalizing
    #: step must run before routing.
    NEEDS_LEGALIZATION = "needs_legalization"
    #: Leaves a legal placement.
    LEGALIZED = "legalized"


def _data(*items: DesignData) -> frozenset[DesignData]:
    return frozenset(items)


@dataclass(frozen=True)
class FlowStepPolicy:
    """The flow's knowledge about one step: category, inputs and design data.

    ``advisory`` steps keep their execution state but neither gate the flow nor
    become the source of physical design artifacts for downstream steps.
    ``input_source`` declares the default edge; an explicit ledger
    ``input_step`` still overrides it.

    ``requires`` must be present for the step to run; without an item of
    ``uses`` the step still runs but its results are degraded (for example
    routing without a clock tree). ``provides`` is what the step adds, and
    ``legality`` alone decides whether the placement is legal afterwards.
    """

    category: FlowStepCategory
    input_source: FlowInputSource = FlowInputSource.PREVIOUS
    advisory: bool = False
    _: KW_ONLY
    requires: frozenset[DesignData] = frozenset()
    uses: frozenset[DesignData] = frozenset()
    provides: frozenset[DesignData] = frozenset()
    legality: PlacementLegality = PlacementLegality.UNCHANGED

    def __post_init__(self) -> None:
        if DesignState.LEGAL in self.provides:
            raise ValueError("placement legality is declared by `legality`, not `provides`")
        if overlap := self.requires & self.uses:
            raise ValueError(f"design data both required and optional: {sorted(overlap)}")


# Every flow step is declared here; a step missing from this table fails the
# exhaustiveness test instead of silently inheriting the PNR default.
FLOW_STEP_POLICIES: Final[dict[str, FlowStepPolicy]] = {
    StepEnum.RTL2GDS.value: FlowStepPolicy(FlowStepCategory.PNR),
    StepEnum.INIT.value: FlowStepPolicy(FlowStepCategory.PNR),
    StepEnum.SYNTHESIS.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.RTL),
        provides=_data(DesignState.NETLIST, AnalysisData.GOLDEN_NETLIST),
    ),
    StepEnum.FLOORPLAN.value: FlowStepPolicy(FlowStepCategory.PNR),
    StepEnum.PRE_FLOORPLAN.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.NETLIST),
        provides=_data(DesignState.FLOORPLAN),
    ),
    StepEnum.MACRO_PLACEMENT.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.FLOORPLAN),
        provides=_data(DesignState.MACROS_PLACED),
    ),
    StepEnum.POST_FLOORPLAN.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.FLOORPLAN),
        uses=_data(DesignState.MACROS_PLACED),
        provides=_data(DesignState.PDN),
    ),
    StepEnum.PREPLACE.value: FlowStepPolicy(
        FlowStepCategory.PNR, requires=_data(DesignState.FLOORPLAN)
    ),
    StepEnum.PLACEMENT.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.FLOORPLAN),
        provides=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    SkippableStepEnum.DIFF_OPT.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    StepEnum.DIFF_SIZING.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    # Inserted clock buffers are left for the legalization step.
    StepEnum.CTS.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        provides=_data(DesignState.CLOCK_TREE),
        legality=PlacementLegality.NEEDS_LEGALIZATION,
    ),
    StepEnum.LEGALIZATION.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    # Routing without a clock tree runs on ideal clocks.
    StepEnum.ROUTING.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.LEGAL),
        uses=_data(DesignState.CLOCK_TREE),
        provides=_data(DesignState.ROUTED),
    ),
    StepEnum.FILLER.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.ROUTED),
        provides=_data(DesignState.FILLED),
    ),
    StepEnum.LVS.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.CHECKER_BATCH,
        requires=_data(DesignState.FILLED),
    ),
    StepEnum.DRC.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.CHECKER_BATCH,
        requires=_data(DesignState.FILLED),
    ),
    StepEnum.ANTENNA_CHECK.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.FILLER,
        advisory=True,
        requires=_data(DesignState.FILLED),
    ),
    SkippableStepEnum.POST_ROUTE_LEC.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.FILLER,
        requires=_data(DesignState.FILLED, AnalysisData.GOLDEN_NETLIST),
    ),
    StepEnum.RCX.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.FILLER,
        requires=_data(DesignState.FILLED),
        provides=_data(AnalysisData.PARASITICS),
    ),
    StepEnum.STA.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.FILLER,
        requires=_data(DesignState.FILLED, AnalysisData.PARASITICS),
        uses=_data(DesignState.CLOCK_TREE),
    ),
    StepEnum.POWER_ANALYSIS.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.FILLER,
        requires=_data(DesignState.FILLED, AnalysisData.PARASITICS),
        uses=_data(DesignState.CLOCK_TREE),
        provides=_data(AnalysisData.POWER),
    ),
    StepEnum.EMIR.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.FILLER,
        advisory=True,
        requires=_data(DesignState.FILLED, DesignState.PDN, AnalysisData.POWER),
        uses=_data(AnalysisData.PARASITICS),
    ),
    StepEnum.HARDEN.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        FlowInputSource.FILLER,
        requires=_data(DesignState.FILLED, AnalysisData.PARASITICS),
        uses=_data(DesignState.CLOCK_TREE),
        provides=_data(DesignState.TAPEOUT_GDS),
    ),
    SkippableStepEnum.CHIP_FINISH.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        FlowInputSource.PREVIOUS,
        requires=_data(DesignState.TAPEOUT_GDS),
        provides=_data(DesignState.CHIP_FINISHED),
    ),
    SkippableStepEnum.DUMMY_FILL.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        FlowInputSource.PREVIOUS,
        requires=_data(DesignState.TAPEOUT_GDS),
        provides=_data(DesignState.DUMMY_FILLED),
    ),
    SkippableStepEnum.GDS_DRC.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.LATEST_PNR,
        requires=_data(DesignState.TAPEOUT_GDS),
    ),
    SkippableStepEnum.DENSITY_CHECK.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.LATEST_PNR,
        requires=_data(DesignState.TAPEOUT_GDS),
    ),
    SkippableStepEnum.GDS_ANTENNA.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.LATEST_PNR,
        requires=_data(DesignState.TAPEOUT_GDS),
    ),
    SkippableStepEnum.GDS_LVS.value: FlowStepPolicy(
        FlowStepCategory.CHECKER,
        FlowInputSource.LATEST_PNR,
        requires=_data(DesignState.TAPEOUT_GDS, DesignState.NETLIST),
    ),
    StepEnum.SIGNOFF.value: FlowStepPolicy(FlowStepCategory.PNR),
    StepEnum.GDS.value: FlowStepPolicy(FlowStepCategory.PNR),
    StepEnum.ABSTRACT_LEF.value: FlowStepPolicy(FlowStepCategory.PNR),
    StepEnum.LEC.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.NETLIST, AnalysisData.GOLDEN_NETLIST),
    ),
    # Sizing legalizes its own changes before it finishes.
    SkippableStepEnum.TIMING_OPT.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    StepEnum.DEFVIEW.value: FlowStepPolicy(FlowStepCategory.PNR),
}

ADVISORY_FLOW_STEPS: Final = frozenset(
    name for name, policy in FLOW_STEP_POLICIES.items() if policy.advisory
)

FLOW_STEP_CATEGORIES: Final[dict[str, FlowStepCategory]] = {
    name: policy.category for name, policy in FLOW_STEP_POLICIES.items()
}


#: Steps a selection may insert after other steps (``[flow] insert_steps``).
#: An inserted step is named ``<step>@<after>`` and follows the policy of
#: ``<step>``; only LEC is insertable, because it reads a netlist and changes
#: nothing (see ``chipcompiler.rtl2gds.lec_insert_anchors``).
INSERTABLE_FLOW_STEPS: Final = frozenset({StepEnum.LEC.value})

#: Separates an inserted step's kind from the step it follows.
INSERTED_STEP_MARK: Final = "@"


def inserted_step_kind(name: str) -> str | None:
    """The insertable step an inserted step name is a copy of (``lec`` for ``lec@cts``).

    Only a canonical inserted name counts: ``lec@`` followed by a step an LEC
    can be inserted after (``rtl2gds.lec_insert_anchors``), so ``lec@bogus`` or
    ``lec@filler`` is no step at all.
    """
    kind, mark, _after = name.partition(INSERTED_STEP_MARK)
    if not mark or kind not in INSERTABLE_FLOW_STEPS:
        return None
    # The rtl2gds chain, which builds on this module, owns the anchors.
    from chipcompiler.rtl2gds.builder import parse_inserted_step

    parsed = parse_inserted_step(name)
    return None if parsed is None else parsed[0]


def flow_step_kind(name: str) -> StepBaseEnum:
    """The step a ledger step *name* runs (``StepEnum.LEC`` for ``lec@cts``).

    Raises ValueError for a name that is neither a flow step nor a canonical
    inserted step.
    """
    return step_from_value(inserted_step_kind(name) or name)


def flow_step_policy(step: StepBaseEnum | str, *, tool: str | None = None) -> FlowStepPolicy:
    """The registered policy for a flow step; unknown names raise.

    An inserted step (``lec@cts``) has the policy of the step it copies.
    A dynamic SPI plugin step whose *tool* resolves to a registered plugin manifest
    (``distribution == "plugin"``) receives a neutral PNR plugin policy so real step
    worker handshakes work without core enum modifications (SPI-04 / Stage C).
    """
    value = str(step)
    try:
        return FLOW_STEP_POLICIES[inserted_step_kind(value) or value]
    except KeyError:
        if tool:
            from chipcompiler.tools.registry import get_tool_manifest

            manifest = get_tool_manifest(tool)
            if manifest is not None and manifest.distribution == "plugin":
                return FlowStepPolicy(
                    category=FlowStepCategory.PNR,
                    legality=PlacementLegality.UNCHANGED,
                )
        raise ValueError(f"no flow policy registered for step: {value!r}") from None


def default_flow_step_category(step: StepBaseEnum | str) -> FlowStepCategory:
    """The category for a declared step name, with a PNR fallback.

    Ledger walks use :func:`flow_step_policy` instead, so a step added
    without a policy fails loudly rather than silently inheriting PNR.
    """
    value = str(step)
    policy = FLOW_STEP_POLICIES.get(inserted_step_kind(value) or value)
    return policy.category if policy is not None else FlowStepCategory.PNR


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


_STEP_ENUMS: tuple[type[StepBaseEnum], ...] = (StepEnum, SkippableStepEnum)


def is_sta_step(step: object) -> bool:
    """Whether *step* is the ECC static-timing step (the only parallel one)."""
    return (
        getattr(step, "tool", None) == ToolName.ECC
        and getattr(step, "name", None) == StepEnum.STA.value
    )


def step_from_value(name: str) -> StepBaseEnum:
    """The step enum member for a persisted step value, across both enums.

    Raises ValueError for an unknown value, mirroring ``StepEnum(name)``.
    """
    for enum in _STEP_ENUMS:
        try:
            return enum(name)
        except ValueError:
            continue
    legal = ", ".join(sorted(member.value for enum in _STEP_ENUMS for member in enum))
    raise ValueError(f"unknown flow step: {name!r}; available steps: {legal}")


class StateEnum(StrEnum):
    """flow running state"""

    Invalid = "Invalid"  # ecc tools or config invalid
    Unstart = "Unstart"  # step unstart
    Success = "Success"  # step run success
    Ongoing = "Ongoing"  # step is running
    Pending = "Pending"  # step is pending
    Imcomplete = "Incomplete"  # Keep the original member name for existing callers.
    Incomplete = Imcomplete
    Skipped = "Skipped"  # step deliberately excluded from this flow
    # Ignored = "Ignored" # step result do not affect flow step


FINISHED_STEP_STATES = frozenset({StateEnum.Success.value, StateEnum.Skipped.value})


def is_finished_step_state(state: object) -> bool:
    """Whether a persisted step state counts as done for selection and skipping.

    Incomplete/Invalid steps are unfinished: resume and rerun selectors
    re-execute them. The removed ``Warning`` state is rejected before rerun
    rather than normalized.
    """
    return state in FINISHED_STEP_STATES
