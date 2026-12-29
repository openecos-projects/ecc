"""``check_flow``: does a step order supply the design data every step needs?

Each step adds the design data it provides, and its placement legality decides
whether the placement is legal afterwards; nothing else is ever taken away.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from chipcompiler.data.types import DesignData, DesignState, PlacementLegality, flow_step_policy


class Severity(StrEnum):
    #: Required design data is missing: the step cannot run.
    ERROR = "error"
    #: Optional design data is missing: the step runs with degraded results.
    WARNING = "warning"


@dataclass(frozen=True, slots=True)
class FlowViolation:
    step: str
    severity: Severity
    missing: frozenset[DesignData]


def check_flow(
    steps: Iterable[str],
    *,
    available: Iterable[DesignData],
    tools: Mapping[str, str] | None = None,
) -> tuple[FlowViolation, ...]:
    """Every violation along *steps*, in flow order.

    *available* is the design data present before the first step, for example
    ``{DesignState.RTL}`` for a flow that starts at synthesis. An unknown step
    name raises ``ValueError``.
    """
    present: set[DesignData] = set(available)
    violations: list[FlowViolation] = []
    for step in steps:
        step_tool = tools.get(step) if tools is not None else None
        policy = flow_step_policy(step, tool=step_tool)
        if missing := policy.requires - present:
            violations.append(FlowViolation(step, Severity.ERROR, missing))
        if missing_optional := policy.uses - present:
            violations.append(FlowViolation(step, Severity.WARNING, missing_optional))
        _advance(step, present, tool=step_tool)
    return tuple(violations)


def step_provides(step: str, item: DesignData, *, tool: str | None = None) -> bool:
    """Whether running *step* makes *item* present; ``LEGAL`` follows its legality."""
    policy = flow_step_policy(step, tool=tool)
    if item is DesignState.LEGAL:
        return policy.legality is PlacementLegality.LEGALIZED
    return item in policy.provides


def design_data_after(
    steps: Iterable[str],
    *,
    available: Iterable[DesignData],
    tool: str | None = None,
    tools: Mapping[str, str] | None = None,
) -> frozenset[DesignData]:
    """The design data present after running *steps* in order from *available*.

    Missing inputs are not checked here; see :func:`check_flow`. An unknown
    step name raises ``ValueError``.
    """
    present: set[DesignData] = set(available)
    for step in steps:
        step_tool = tools.get(step, tool) if tools is not None else tool
        _advance(step, present, tool=step_tool)
    return frozenset(present)


def design_states_after(
    step: str, states: Iterable[DesignState], *, tool: str | None = None
) -> frozenset[DesignState]:
    """The design states the output design of *step* carries.

    *states* are the states of the design the step read. An unknown step name
    raises ``ValueError``.
    """
    present = design_data_after([step], available=states, tool=tool)
    return frozenset(item for item in present if isinstance(item, DesignState))


def _advance(step: str, present: set[DesignData], *, tool: str | None = None) -> None:
    policy = flow_step_policy(step, tool=tool)
    present |= policy.provides
    match policy.legality:
        case PlacementLegality.LEGALIZED:
            present.add(DesignState.LEGAL)
        case PlacementLegality.NEEDS_LEGALIZATION:
            present.discard(DesignState.LEGAL)
        case PlacementLegality.UNCHANGED:
            pass
