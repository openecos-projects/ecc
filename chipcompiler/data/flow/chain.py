"""Select design inputs from the step records chosen by FlowInputResolver."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.policy import (
    FlowInputResolver,
    explicit_input_step,
    step_name,
    step_tool,
)
from chipcompiler.data.types import (
    LEC_STEP_TOOLS,
    POST_HARDEN_GDS_STEPS,
    POST_HARDEN_STEPS,
    DesignState,
    FlowInputSource,
    SkippableStepEnum,
    StepEnum,
    flow_step_policy,
    inserted_step_kind,
)
from chipcompiler.data.workspace.models import OriginDesign, WorkspaceStep

#: Steps that write only a GDS: the step after one takes its DEF/Verilog
#: from that step's own inputs.
_PRESERVE_DEF_VERILOG_SOURCES: Final = frozenset((StepEnum.HARDEN.value, *POST_HARDEN_GDS_STEPS))


@dataclass(frozen=True)
class StepChainInputs:
    """The design files a step takes from the chain (``None`` = not wired)."""

    def_: Path | None
    verilog: Path | None
    db: Path | str | None
    #: The latest GDS, wired to post-harden steps only.
    gds: Path | None


def _path(value: Path | str | None) -> Path | None:
    return Path(value) if value else None


def uses_frozen_filler(
    records: Sequence[Mapping[str, object]], record: Mapping[str, object]
) -> bool:
    """A range entering with a filled design reads it from origin across analysis steps."""
    if not records or explicit_input_step(record):
        return False
    policy = flow_step_policy(step_name(record), tool=step_tool(record))
    first = flow_step_policy(step_name(records[0]), tool=step_tool(records[0]))
    return (
        policy.input_source is FlowInputSource.FILLER
        and DesignState.FILLED in first.requires
        and not any(step_name(row) == StepEnum.FILLER.value for row in records)
    )


def input_verilog_source(records: Sequence[FlowStepEntry], index: int) -> str | None:
    """Trace a ledger input through GDS-only steps which pass their Verilog through."""
    resolver = FlowInputResolver(records)
    source = resolver.input_step_name(index)
    while source in _PRESERVE_DEF_VERILOG_SOURCES:
        index = next(i for i in reversed(range(index)) if records[i]["name"] == source)
        source = resolver.input_step_name(index)
    return None if uses_frozen_filler(records, records[index]) else source


def select_chain_inputs(
    design: OriginDesign,
    record: FlowStepEntry,
    source: WorkspaceStep | None,
    synthesis: WorkspaceStep | None,
    *,
    workspace_dir: Path,
    synthesis_rtl: Callable[[WorkspaceStep], Path | None],
) -> StepChainInputs:
    """Resolve origin and upstream inputs identically for execution and inspection.

    Across ``harden`` and the GDS-only post-harden steps the DEF/Verilog of
    their own inputs is passed on, so a later post-harden step (``gds_lvs``,
    ``chip_finish``) gets the latest GDS together with the final DEF/Verilog.
    """
    if source is None:
        def_path = design.origin_def
        verilog = design.origin_verilog
        db = None
    elif source.name in _PRESERVE_DEF_VERILOG_SOURCES:
        def_path = source.input.def_ or source.output.def_
        verilog = source.input.verilog or source.output.verilog
        db = source.input.db
    else:
        def_path = source.output.def_
        verilog = source.output.verilog
        db = source.output.db
    gds = None
    if source is not None and record["name"] in POST_HARDEN_STEPS:
        gds = getattr(source.output, "gds", None) or source.input.gds
    if record["tool"] in LEC_STEP_TOOLS:
        inserted = inserted_step_kind(record["name"]) is not None
        if explicit := (record.get("info") or {}).get("golden_verilog"):
            db = workspace_dir / explicit
        elif source is None and design.golden_verilog:
            db = design.golden_verilog
        elif inserted and source and source.name == StepEnum.SYNTHESIS.value:
            db = synthesis_rtl(source)
        elif inserted or record["name"] == SkippableStepEnum.POST_ROUTE_LEC.value:
            db = (
                design.golden_verilog
                or (synthesis.output.verilog if synthesis else None)
                or design.origin_verilog
            )
    return StepChainInputs(def_=_path(def_path), verilog=_path(verilog), db=db, gds=_path(gds))
