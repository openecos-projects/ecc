"""Flow policies and predicates over the domain vocabulary."""

from dataclasses import KW_ONLY, dataclass
from enum import StrEnum
from typing import Final

from chipcompiler.data.flow.definition import (
    DEFAULT_LEC_ENGINE,
    DEFAULT_MAX_PARALLEL_STEPS,
    DEFAULT_SKIP_STEPS,
    LEC_STEP_TOOLS,
    LEGACY_TOOL_NAMES,
    POST_HARDEN_GDS_STEPS,
    POST_HARDEN_STEPS,
    RETIRED_FLOW_STEPS,
    RETIRED_STEP_MIGRATIONS,
    LECEngineEnum,
    SkippableStepEnum,
    StateEnum,
    StepBaseEnum,
    StepEnum,
    ToolName,
    retired_step_migration_hint,
)
from chipcompiler.data.flow.insertion import (
    INSERTABLE_FLOW_STEPS,
    INSERTED_STEP_MARK,
    inserted_step_kind,
)

__all__ = [
    "ADVISORY_FLOW_STEPS",
    "AnalysisData",
    "DEFAULT_LEC_ENGINE",
    "DEFAULT_MAX_PARALLEL_STEPS",
    "DEFAULT_SKIP_STEPS",
    "DesignData",
    "DesignState",
    "FINISHED_STEP_STATES",
    "FLOW_STEP_CATEGORIES",
    "FLOW_STEP_POLICIES",
    "FlowInputSource",
    "FlowStepCategory",
    "FlowStepPolicy",
    "INSERTABLE_FLOW_STEPS",
    "INSERTED_STEP_MARK",
    "LECEngineEnum",
    "LEC_STEP_TOOLS",
    "LEGACY_STEP_POLICIES",
    "LEGACY_TOOL_NAMES",
    "POST_HARDEN_GDS_STEPS",
    "POST_HARDEN_STEPS",
    "PlacementLegality",
    "RETIRED_FLOW_STEPS",
    "RETIRED_STEP_MIGRATIONS",
    "SkippableStepEnum",
    "StateEnum",
    "StepBaseEnum",
    "StepEnum",
    "ToolName",
    "default_flow_step_category",
    "flow_step_kind",
    "flow_step_policy",
    "inserted_step_kind",
    "is_finished_step_state",
    "is_sta_step",
    "retired_step_migration_hint",
    "step_from_value",
]


class FlowStepCategory(StrEnum):
    """Input chaining behavior for persisted flow steps."""

    PNR = "PNR"
    CHECKER = "CHECKER"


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
    StepEnum.PLACEMENT.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.FLOORPLAN),
        provides=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    # PlaceOpt ccopt_unified performs built-in post-CTS Abacus legalization.
    StepEnum.CTS.value: FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        provides=_data(DesignState.CLOCK_TREE),
        legality=PlacementLegality.LEGALIZED,
    ),
    # Routing without a clock tree runs on ideal/virtual clocks.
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
    StepEnum.DEFVIEW.value: FlowStepPolicy(FlowStepCategory.PNR),
}

# Read-only policies for the 5 retired legacy steps so historical workspaces
# produced by DreamPlace/Sizer can still be inspected without mutation.
LEGACY_STEP_POLICIES: Final[dict[str, FlowStepPolicy]] = {
    "preplace": FlowStepPolicy(FlowStepCategory.PNR, requires=_data(DesignState.FLOORPLAN)),
    "diff_opt": FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    "diff_sizing": FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    "legalization": FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
    "timing_optimization": FlowStepPolicy(
        FlowStepCategory.PNR,
        requires=_data(DesignState.PLACED),
        legality=PlacementLegality.LEGALIZED,
    ),
}

ADVISORY_FLOW_STEPS: Final = frozenset(
    name for name, policy in FLOW_STEP_POLICIES.items() if policy.advisory
)

FLOW_STEP_CATEGORIES: Final[dict[str, FlowStepCategory]] = {
    name: policy.category for name, policy in FLOW_STEP_POLICIES.items()
}


def flow_step_kind(name: str) -> StepBaseEnum:
    """The step a ledger step *name* runs (``StepEnum.LEC`` for ``lec@cts``).

    Raises ValueError for a name that is neither a flow step nor a canonical
    inserted step.
    """
    return step_from_value(inserted_step_kind(name) or name)


def flow_step_policy(
    step: StepBaseEnum | str, *, tool: str | None = None, allow_legacy: bool = False
) -> FlowStepPolicy:
    """The registered policy for a flow step; unknown names raise.

    An inserted step (``lec@cts``) has the policy of the step it copies.
    Historical workspaces containing retired legacy steps are readable when
    *allow_legacy* is True or when *tool* is a retired legacy tool identifier.
    A dynamic SPI plugin step whose *tool* resolves to a registered plugin manifest
    (``distribution == "plugin"``) receives a neutral PNR plugin policy so real step
    worker handshakes work without core enum modifications (SPI-04 / Stage C).
    """
    value = str(step)
    kind = inserted_step_kind(value, allow_legacy=allow_legacy or (tool in LEGACY_TOOL_NAMES))
    lookup = kind or value
    if lookup in FLOW_STEP_POLICIES:
        if lookup == StepEnum.CTS.value and tool == ToolName.ECC.value and allow_legacy:
            return FlowStepPolicy(
                FlowStepCategory.PNR,
                requires=_data(DesignState.PLACED),
                provides=_data(DesignState.CLOCK_TREE),
                legality=PlacementLegality.NEEDS_LEGALIZATION,
            )
        return FLOW_STEP_POLICIES[lookup]
    if lookup in LEGACY_STEP_POLICIES and (allow_legacy or tool in LEGACY_TOOL_NAMES):
        return LEGACY_STEP_POLICIES[lookup]
    if tool:
        from chipcompiler.data.tool.manifests import get_tool_manifest

        manifest = get_tool_manifest(tool)
        if manifest is not None and manifest.distribution == "plugin":
            return FlowStepPolicy(
                category=FlowStepCategory.PNR,
                legality=PlacementLegality.UNCHANGED,
            )
    if hint := retired_step_migration_hint(lookup):
        raise ValueError(hint)
    raise ValueError(f"no flow policy registered for step: {value!r}")


def default_flow_step_category(step: StepBaseEnum | str) -> FlowStepCategory:
    """The category for a declared step name, with a PNR fallback.

    Ledger walks use :func:`flow_step_policy` instead, so a step added
    without a policy fails loudly rather than silently inheriting PNR.
    """
    value = str(step)
    kind = inserted_step_kind(value, allow_legacy=True) or value
    policy = FLOW_STEP_POLICIES.get(kind) or LEGACY_STEP_POLICIES.get(kind)
    return policy.category if policy is not None else FlowStepCategory.PNR


_STEP_ENUMS: tuple[type[StepBaseEnum], ...] = (StepEnum, SkippableStepEnum)


def is_sta_step(step: object) -> bool:
    """Whether *step* is the ECC static-timing step (the only parallel one)."""
    return (
        getattr(step, "tool", None) == ToolName.ECC
        and getattr(step, "name", None) == StepEnum.STA.value
    )


def step_from_value(name: str) -> StepBaseEnum:
    """The step enum member for a persisted step value, across both enums.

    Raises ValueError for an unknown or retired value, mirroring ``StepEnum(name)``.
    """
    for enum in _STEP_ENUMS:
        try:
            return enum(name)
        except ValueError:
            continue
    if hint := retired_step_migration_hint(name):
        raise ValueError(hint)
    legal = ", ".join(sorted(member.value for enum in _STEP_ENUMS for member in enum))
    raise ValueError(f"unknown flow step: {name!r}; available steps: {legal}")


FINISHED_STEP_STATES = frozenset({StateEnum.Success.value, StateEnum.Skipped.value})


def is_finished_step_state(state: object) -> bool:
    """Whether a persisted step state counts as done for selection and skipping.

    Incomplete/Invalid steps are unfinished: resume and rerun selectors
    re-execute them. The removed ``Warning`` state is rejected before rerun
    rather than normalized.
    """
    return state in FINISHED_STEP_STATES
