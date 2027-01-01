"""Flow selection, preset discovery and construction over the domain chain."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from chipcompiler.data.flow.insertion import (
    filter_flow_steps,
    insert_flow_steps,
    inserted_step_kind,
    inserted_step_name,
    lec_insert_anchors,
    parse_inserted_step,
    resolve_insert_steps,
)

from .definition import (
    DEFAULT_LEC_ENGINE,
    DEFAULT_SKIP_STEPS,
    LEC_STEP_TOOLS,
    RETIRED_STEP_MIGRATIONS,
    LECEngineEnum,
    SkippableStepEnum,
    StateEnum,
    StepBaseEnum,
    StepEnum,
    ToolName,
    _rtl2gds_chain,
    retired_step_migration_hint,
    rtl2gds_step_names,
)

__all__ = [
    "BuiltStep",
    "LECEngineEnum",
    "NoClockDecision",
    "build_defview_flow",
    "build_flow_range",
    "build_rtl2gds_flow",
    "build_syn_sta_flow",
    "build_synthesis_lec_flow",
    "filter_flow_steps",
    "get_flow_builders",
    "insert_flow_steps",
    "inserted_step_kind",
    "inserted_step_name",
    "lec_insert_anchors",
    "normalize_skip_steps",
    "parse_inserted_step",
    "preset_flow",
    "resolve_insert_steps",
    "resolve_klayout_signoff",
    "resolve_lec_engine",
    "resolve_no_clock",
    "resolve_skip_steps",
    "rtl2gds_step_names",
    "substitute_lec_engine",
]

#: One built chain entry: (step, tool, state).
BuiltStep = tuple[StepBaseEnum | str, str, StateEnum | str]

_NO_CLOCK_SKIP_STEPS: Final = frozenset({StepEnum.CTS.value})


@dataclass(frozen=True)
class NoClockDecision:
    """Effective no-clock policy and how it was decided."""

    enabled: bool
    source: Literal["explicit", "inferred", "off"]


def _clock_name_from_materials(materials: Mapping[str, object]) -> str:
    key = "clock_port" if "clock_port" in materials else "clock"
    if key not in materials:
        return ""
    raw = materials[key]
    if not isinstance(raw, str):
        raise ValueError(
            f"{key} clock material must be a string, not {type(raw).__name__}: {raw!r}"
        )
    return raw.strip()


def resolve_no_clock(
    flow_config: Mapping[str, object] | None = None,
    *,
    materials: Mapping[str, object] | None = None,
) -> NoClockDecision:
    """Resolve explicit no-clock policy, optionally inferring it from materials.

    A declared ``no_clock`` flag must be a boolean and always takes precedence.
    Without a flag, supplied materials infer no-clock when their clock name is
    absent, empty or whitespace-only. ``clock_port`` is canonical; ``clock`` is
    its compatibility alias. Clock names must be strings. Omitting ``materials``
    disables inference.
    """
    if isinstance(flow_config, Mapping) and "no_clock" in flow_config:
        flag = flow_config["no_clock"]
        if not isinstance(flag, bool):
            raise ValueError(f"no_clock must be a boolean, not {type(flag).__name__}: {flag!r}")
        if flag:
            return NoClockDecision(enabled=True, source="explicit")
        return NoClockDecision(enabled=False, source="off")
    if materials is not None:
        if not isinstance(materials, Mapping):
            raise ValueError(f"clock materials must be a mapping, not {type(materials).__name__}")
        if not _clock_name_from_materials(materials):
            return NoClockDecision(enabled=True, source="inferred")
    return NoClockDecision(enabled=False, source="off")


def resolve_lec_engine(flow_config: Mapping[str, object] | None) -> LECEngineEnum:
    """The LEC engine a flow config declares.

    Presence-keyed like the skip policy: an absent ``lec_engine`` key yields
    the code default; a declared value validates through
    :meth:`LECEngineEnum.from_value`.
    """
    if not isinstance(flow_config, Mapping) or "lec_engine" not in flow_config:
        return DEFAULT_LEC_ENGINE
    return LECEngineEnum.from_value(flow_config["lec_engine"])


def resolve_klayout_signoff(flow_config: Mapping[str, object] | None) -> bool:
    """Whether a flow runs the post-harden KLayout steps (``[flow] klayout_signoff``).

    Absent means off. A declared flag must be a boolean; anything else is
    rejected rather than coerced.
    """
    if not isinstance(flow_config, Mapping) or "klayout_signoff" not in flow_config:
        return False
    flag = flow_config["klayout_signoff"]
    if not isinstance(flag, bool):
        raise ValueError(f"klayout_signoff must be a boolean, not {type(flag).__name__}: {flag!r}")
    return flag


def resolve_skip_steps(
    flow_config: Mapping[str, object] | None,
    *,
    materials: Mapping[str, object] | None = None,
) -> tuple[str, ...]:
    """The effective skip policy carried by a flow config.

    Presence-keyed: an absent ``skip_steps`` key starts from the code default;
    an explicitly empty list starts empty (see :func:`normalize_skip_steps`).
    Effective no-clock mode folds the clock-dependent placement and timing
    steps into either starting policy. The post-harden KLayout steps are no
    skip: they are in the chain only with ``klayout_signoff``
    (:func:`build_rtl2gds_flow`). Whether the remaining steps
    can run is decided by their capabilities
    (:func:`chipcompiler.data.flow.plan.plan_flow`), not here.
    """
    no_clock = resolve_no_clock(flow_config, materials=materials).enabled
    if not isinstance(flow_config, Mapping) or "skip_steps" not in flow_config:
        requested: set[str] = set(DEFAULT_SKIP_STEPS)
    else:
        requested = set(normalize_skip_steps(flow_config["skip_steps"]))
    if no_clock:
        requested.update(_NO_CLOCK_SKIP_STEPS)
    return tuple(name for name in rtl2gds_step_names() if name in requested)


def normalize_skip_steps(raw: object) -> tuple[str, ...]:
    """A declared ``skip_steps`` list, validated and in canonical chain order.

    Entries must name steps of the rtl2gds chain exactly and are returned
    deduplicated (idempotently). ``lec`` is accepted and dropped: it was a
    chain step, and existing ecc.toml, project.json and params.toml files still
    list it; an LEC is inserted with ``insert_steps`` instead. No flow policy
    is applied: :func:`resolve_skip_steps` gives what a flow skips.
    """
    if not isinstance(raw, list):
        raise ValueError(f"skip_steps must be a list, not {type(raw).__name__}: {raw!r}")
    requested = set()
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError(f"skip_steps entries must be strings, not {entry!r}")
        requested.add(entry.strip())
    requested.discard(StepEnum.LEC.value)
    chain_names = rtl2gds_step_names()
    unknown = sorted(requested - set(chain_names))
    if unknown:
        retired = [name for name in unknown if name in RETIRED_STEP_MIGRATIONS]
        if retired:
            hints = "; ".join(
                retired_step_migration_hint(name) or f"retired step {name!r}" for name in retired
            )
            raise ValueError(f"skip_steps names retired flow steps: {hints}")
        raise ValueError(
            f"skip_steps names unknown flow steps: {', '.join(unknown)}; "
            f"flow steps: {', '.join(chain_names)}"
        )
    return tuple(name for name in chain_names if name in requested)


def substitute_lec_engine(
    steps: list[BuiltStep], lec_engine: LECEngineEnum | str = DEFAULT_LEC_ENGINE
) -> list[BuiltStep]:
    """Replace the tool of a built chain's LEC entries with the engine.

    For callers that build a preset chain through the no-arg discovery
    table (CLI run creation, preflight) and apply the configured engine
    afterwards — the same rule the canonical builders apply at
    construction time.
    """
    lec_tool = LECEngineEnum.from_value(lec_engine).value

    def is_lec(step: StepBaseEnum | str) -> bool:
        name = str(step)
        return (
            name == SkippableStepEnum.POST_ROUTE_LEC.value
            or inserted_step_kind(name) == StepEnum.LEC.value
        )

    return [
        (step, lec_tool if is_lec(step) and tool in LEC_STEP_TOOLS else tool, state)
        for step, tool, state in steps
    ]


def build_rtl2gds_flow(
    *,
    skip: Collection[str] = (),
    lec_engine: LECEngineEnum | str = DEFAULT_LEC_ENGINE,
    insert: Collection[str] = (),
    klayout_signoff: bool = False,
) -> list:
    """The rtl2gds chain; the post-harden KLayout steps join it with *klayout_signoff*."""
    lec_tool = LECEngineEnum.from_value(lec_engine).value
    steps = [
        (step, lec_tool if tool is None else tool, StateEnum.Unstart)
        for step, tool in _rtl2gds_chain(klayout_signoff=klayout_signoff)
    ]
    return insert_flow_steps(filter_flow_steps(steps, skip), insert, lec_engine)


def build_flow_range(
    from_step: str | StepBaseEnum,
    to_step: str | StepBaseEnum,
    *,
    skip: Collection[str] = (),
    lec_engine: LECEngineEnum | str = DEFAULT_LEC_ENGINE,
    insert: Collection[str] = (),
    klayout_signoff: bool = False,
) -> list:
    """Return the inclusive canonical RTL-to-GDS range requested by a workspace.

    The RTL-to-GDS chain is owned by :func:`build_rtl2gds_flow`; partial flows
    are always slices of that chain rather than a second hand-maintained list.
    Skipped steps are excluded from the chain first, so a skipped step cannot
    serve as a range boundary (it is unknown in the filtered chain). Inserted
    steps follow their step inside the range, the range's last step included.
    """
    steps = build_rtl2gds_flow(skip=skip, lec_engine=lec_engine, klayout_signoff=klayout_signoff)
    names = [str(step) for step, _tool, _state in steps]
    first = str(from_step)
    last = str(to_step)
    if first not in names or last not in names:
        for boundary in (first, last):
            if hint := retired_step_migration_hint(boundary):
                raise ValueError(hint)
        available = ", ".join(names)
        raise ValueError(
            f"unknown flow step: {from_step!r} -> {to_step!r}; available steps: {available}"
        )
    start_index = names.index(first)
    end_index = names.index(last)
    if start_index > end_index:
        raise ValueError(f"flow range is reversed: {from_step!r} -> {to_step!r}")
    return insert_flow_steps(steps[start_index : end_index + 1], insert, lec_engine)


def build_syn_sta_flow() -> list:
    steps = []

    steps.append((StepEnum.SYNTHESIS, ToolName.YOSYS.value, StateEnum.Unstart))

    return steps


def build_synthesis_lec_flow(*, lec_engine: LECEngineEnum | str = DEFAULT_LEC_ENGINE) -> list:
    lec_tool = LECEngineEnum.from_value(lec_engine).value
    steps = []

    steps.append((StepEnum.SYNTHESIS, ToolName.YOSYS.value, StateEnum.Unstart))
    steps.append(
        (
            inserted_step_name(StepEnum.LEC.value, StepEnum.SYNTHESIS.value),
            lec_tool,
            StateEnum.Unstart,
        )
    )

    return steps


def build_defview_flow() -> list:
    """LEF+DEF layout preview: load the design DEF and export a geometry snapshot."""
    return [(StepEnum.DEFVIEW, ToolName.ECC.value, StateEnum.Unstart)]


def get_flow_builders() -> dict[str, Callable[[], list[BuiltStep]]]:
    """Discover flow presets from the build_*_flow defs in this module."""
    builders = {}
    for name, fn in globals().items():
        if not (callable(fn) and name.startswith("build_") and name.endswith("_flow")):
            continue
        preset = name[len("build_") : -len("_flow")]
        if preset:
            builders[preset] = fn
    return builders


def preset_flow(preset: str, *, klayout_signoff: bool = False) -> list[BuiltStep] | None:
    """The steps of *preset*, ``None`` for an unknown preset.

    The ``rtl2gds`` preset runs on to the post-harden KLayout steps with
    *klayout_signoff*; the other presets never include them.
    """
    builder = get_flow_builders().get(preset)
    if builder is None:
        return None
    if klayout_signoff and preset == "rtl2gds":
        return build_rtl2gds_flow(klayout_signoff=True)
    return builder()


def _entries_of(steps) -> list[tuple[str, str, str]]:
    return [
        (
            str(step),
            str(tool),
            str(state),
        )
        for step, tool, state in steps
    ]


def _canonical_rtl2gds_flow_entries(*, klayout_signoff: bool = False) -> list[tuple[str, str, str]]:
    return _entries_of(build_rtl2gds_flow(klayout_signoff=klayout_signoff))


def _selected_dynamic_flow_step_names(
    flow_config: dict,
    canonical_steps: list[tuple[str, str, str]],
) -> list[str]:
    canonical_names = [name for name, _tool, _state in canonical_steps]
    canonical_name_set = set(canonical_names)

    raw_steps = flow_config.get("steps", [])
    if isinstance(raw_steps, str):
        raw_steps = [raw_steps]
    if isinstance(raw_steps, (list, tuple)):
        requested = {
            name
            for name in (_normalize_flow_step_name(item) for item in raw_steps)
            if name in canonical_name_set
        }
        if requested:
            return [name for name in canonical_names if name in requested]

    start_step = _normalize_flow_step_name(flow_config.get("start_step"))
    end_step = _normalize_flow_step_name(flow_config.get("end_step"))
    if start_step not in canonical_name_set or end_step not in canonical_name_set:
        return []

    start_index = canonical_names.index(start_step)
    end_index = canonical_names.index(end_step)
    start = min(start_index, end_index)
    end = max(start_index, end_index)
    return canonical_names[start : end + 1]


def _normalize_flow_step_name(value) -> str:
    return str(value or "").strip()
