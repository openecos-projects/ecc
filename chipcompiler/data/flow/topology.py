# pyright: strict
"""Persist each ledger step's parallel stage, design input, and data needs."""

from collections.abc import Mapping, Sequence
from typing import Final, cast

from chipcompiler.data.flow.chain import uses_frozen_filler
from chipcompiler.data.flow.document import (
    FLOW_TOPOLOGY_FIELD,
    FlowDocument,
    FlowStepTopology,
    FlowTopology,
)
from chipcompiler.data.flow.needs import plan_needs
from chipcompiler.data.flow.plan import PlannedStep
from chipcompiler.data.flow.policy import (
    FlowInputResolver,
    FlowInputStepError,
    analysis_wave_end,
    is_skipped_record,
    ledger_category,
    step_name,
    step_tool,
)
from chipcompiler.data.types import SkippableStepEnum, inserted_step_kind

#: Schema version of the ``topology`` object embedded in ``home/flow.json``.
FLOW_TOPOLOGY_SCHEMA_VERSION: Final = 1

_OPTIONAL_STEPS: Final = frozenset(member.value for member in SkippableStepEnum)


def build_flow_topology(records: Sequence[Mapping[str, object]]) -> FlowTopology:
    """Compute the persisted ``topology`` projection for ordered ledger *records*."""
    names: list[str] = []
    seen: set[str] = set()
    planned: list[PlannedStep] = []
    for record in records:
        name = step_name(record)
        if not name:
            raise ValueError("flow step has no name")
        if name in seen:
            raise ValueError(f"duplicate flow step in ledger: {name!r}")
        ledger_category(record)
        seen.add(name)
        names.append(name)
        inserted = inserted_step_kind(name) is not None
        planned.append(
            PlannedStep(
                name=name,
                tool=step_tool(record),
                enabled=not is_skipped_record(record),
                optional=inserted or name in _OPTIONAL_STEPS,
                inserted=inserted,
            )
        )

    stages: list[int] = []
    stage_number = 0
    start = 0
    while start < len(records):
        end = analysis_wave_end(records, start)
        stage_number += 1
        stages.extend([stage_number] * (end - start))
        start = end

    resolver = FlowInputResolver(records)
    step_needs = plan_needs(planned)
    steps: dict[str, FlowStepTopology] = {}
    for index, name in enumerate(names):
        steps[name] = {
            "stage": stages[index],
            "design_source": None
            if uses_frozen_filler(records, records[index])
            else resolver.input_step_name(index),
            "needs": dict(step_needs[index].producers),
        }
    return {
        "schema_version": FLOW_TOPOLOGY_SCHEMA_VERSION,
        "steps": steps,
    }


def stamp_flow_topology(document: FlowDocument | dict[str, object]) -> None:
    """Update ``document["topology"]`` from ``document["steps"]`` in place.

    Removes any stale ``topology`` when the ledger steps cannot form a valid
    topology (for example, malformed or unregistered synthetic records).
    """
    target = cast("dict[str, object]", document)
    raw_steps = target.get("steps")
    if not isinstance(raw_steps, list):
        target.pop(FLOW_TOPOLOGY_FIELD, None)
        return
    records: list[Mapping[str, object]] = []
    for item in cast("list[object]", raw_steps):
        if not isinstance(item, dict):
            target.pop(FLOW_TOPOLOGY_FIELD, None)
            return
        records.append(cast("Mapping[str, object]", item))
    try:
        target[FLOW_TOPOLOGY_FIELD] = build_flow_topology(records)
    except (ValueError, FlowInputStepError):
        target.pop(FLOW_TOPOLOGY_FIELD, None)
