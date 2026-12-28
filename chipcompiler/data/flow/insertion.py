"""Canonical inserted-step grammar and ordering."""

from collections.abc import Collection, Mapping
from functools import cache
from typing import Final

from .definition import (
    _RTL2GDS_CHAIN,
    DEFAULT_LEC_ENGINE,
    RETIRED_FLOW_STEPS,
    RETIRED_STEP_MIGRATIONS,
    LECEngineEnum,
    StateEnum,
    StepEnum,
    rtl2gds_step_names,
)

#: Steps a selection may insert after other steps (``[flow] insert_steps``).
#: An inserted step is named ``<step>@<after>`` and follows the policy of
#: ``<step>``; only LEC is insertable, because it reads a netlist and changes
#: nothing (see ``lec_insert_anchors``).
INSERTABLE_FLOW_STEPS: Final = frozenset({StepEnum.LEC.value})

#: Separates an inserted step's kind from the step it follows.
INSERTED_STEP_MARK: Final = "@"


def inserted_step_kind(name: str, *, allow_legacy: bool = False) -> str | None:
    """The insertable step an inserted step name is a copy of (``lec`` for ``lec@cts``).

    Only a canonical inserted name counts: ``lec@`` followed by a step an LEC
    can be inserted after (``lec_insert_anchors``), so ``lec@bogus`` or
    ``lec@filler`` is no step at all. When *allow_legacy* is True, historical
    retired LEC anchors (e.g. ``lec@timing_optimization``) are also recognized
    for read-only workspace inspection.
    """
    kind, mark, _after = name.partition(INSERTED_STEP_MARK)
    if not mark or kind not in INSERTABLE_FLOW_STEPS:
        return None
    parsed = parse_inserted_step(name, allow_legacy=allow_legacy)
    return None if parsed is None else parsed[0]


def lec_insert_anchors() -> tuple[str, ...]:
    """The steps an LEC can be inserted after (``[flow] insert_steps``), in chain order.

    The design-building steps from Synthesis up to filler, each of which
    writes a netlist an LEC can check: ``lec@synthesis`` compares the RTL with
    the mapped netlist (kepler-formal SEC), a later one compares the step's
    netlist with the synthesis netlist. filler has ``post_route_lec``.
    """
    names = rtl2gds_step_names()
    first = names.index(StepEnum.SYNTHESIS.value)
    last = names.index(StepEnum.FILLER.value)
    return tuple(step.value for step, tool in _RTL2GDS_CHAIN[first:last] if tool is not None)


def inserted_step_name(step: str, after: str) -> str:
    """The ledger name of *step* inserted after *after*: ``lec@cts``."""
    return f"{step}{INSERTED_STEP_MARK}{after}"


def parse_inserted_step(name: str, *, allow_legacy: bool = False) -> tuple[str, str] | None:
    """(step, the step it follows) of a canonical inserted step name, else None."""
    parsed = _canonical_inserted_steps().get(name)
    if parsed is not None or not allow_legacy:
        return parsed
    return _legacy_inserted_steps().get(name)


@cache
def _canonical_inserted_steps() -> dict[str, tuple[str, str]]:
    """Every canonical inserted step name, with (step, the step it follows)."""
    return {
        inserted_step_name(kind, anchor): (kind, anchor)
        for kind in sorted(INSERTABLE_FLOW_STEPS)
        for anchor in lec_insert_anchors()
    }


@cache
def _legacy_inserted_steps() -> dict[str, tuple[str, str]]:
    """Historical retired LEC anchors recognized for read-only inspection only."""
    return {
        inserted_step_name(kind, anchor): (kind, anchor)
        for kind in sorted(INSERTABLE_FLOW_STEPS)
        for anchor in sorted(RETIRED_FLOW_STEPS)
    }


def resolve_insert_steps(flow_config: Mapping[str, object] | None) -> tuple[str, ...]:
    """The inserted steps a flow config declares (``[flow] insert_steps``).

    Nothing is inserted when the key is absent. Entries are ``STEP@AFTER``
    with canonical step names (``lec@timing_optimization``). Only an
    insertable step (LEC) can be inserted, after a step of
    :func:`lec_insert_anchors`, at most once per step. Returns canonical
    names ordered by the step they follow; raises ``ValueError`` otherwise.
    """
    if not isinstance(flow_config, Mapping) or "insert_steps" not in flow_config:
        return ()
    raw = flow_config["insert_steps"]
    if not isinstance(raw, list):
        raise ValueError(f"insert_steps must be a list, not {type(raw).__name__}: {raw!r}")
    anchors = lec_insert_anchors()
    requested: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError(f"insert_steps entries must be strings, not {entry!r}")
        step, mark, after = entry.partition(INSERTED_STEP_MARK)
        if not mark or not step.strip() or not after.strip():
            raise ValueError(
                f"insert_steps entry {entry!r} must be STEP{INSERTED_STEP_MARK}AFTER, "
                f"for example lec{INSERTED_STEP_MARK}{StepEnum.CTS.value}"
            )
        if step.strip() not in INSERTABLE_FLOW_STEPS:
            raise ValueError(
                f"insert_steps entry {entry!r}: only "
                f"{', '.join(sorted(INSERTABLE_FLOW_STEPS))} can be inserted"
            )
        anchor = after.strip()
        if anchor not in anchors:
            if replacement := RETIRED_STEP_MIGRATIONS.get(anchor):
                raise ValueError(
                    f"insert_steps entry {entry!r} uses retired anchor {anchor!r}; "
                    f"migrate to 'lec@{replacement}' (available anchors: {', '.join(anchors)})"
                )
            raise ValueError(
                f"insert_steps entry {entry!r}: lec can be inserted after {', '.join(anchors)}"
            )
        requested.add(anchor)
    return tuple(
        inserted_step_name(StepEnum.LEC.value, anchor) for anchor in anchors if anchor in requested
    )


def insert_flow_steps(
    steps: list, insert: Collection[str], lec_engine: LECEngineEnum | str = DEFAULT_LEC_ENGINE
) -> list:
    """*steps* with each inserted step right after the step it follows.

    An inserted step runs exactly when the step it follows runs: one whose
    step is not in *steps* (skipped, or outside a range) is left out, and so
    is one *steps* already holds (``synthesis_lec`` builds ``lec@synthesis``).
    Inserted LEC steps use *lec_engine*.
    """
    lec_tool = LECEngineEnum.from_value(lec_engine).value
    following: dict[str, str] = {}
    for name in insert:
        parsed = parse_inserted_step(name)
        if parsed is None:
            raise ValueError(f"not an inserted step: {name!r}")
        following[parsed[1]] = name
    names = [str(entry[0]) for entry in steps]
    result = []
    for name, entry in zip(names, steps, strict=True):
        result.append(entry)
        if name in following and following[name] not in names:
            result.append((following[name], lec_tool, StateEnum.Unstart))
    return result


def filter_flow_steps(steps: list, skip: Collection[str]) -> list:
    """Drop the skipped step entries from a built step list, order untouched.

    An inserted entry a chain builds itself (``synthesis_lec``) goes with the
    step it follows.
    """
    excluded = set(skip)

    def kept(entry) -> bool:
        name = str(entry[0])
        parsed = parse_inserted_step(name)
        return name not in excluded and (parsed is None or parsed[1] not in excluded)

    return [entry for entry in steps if kept(entry)]
