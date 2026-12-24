"""Read the period of literal create_generated_clock commands without executing Tcl.

The scenario scales limits by clock period. The engines that read the scenario
offer no common query for it: iSTA has no attribute command, and OpenSTA reports
a generated clock's period as zero until it has built the clock network.
"""

import math
import re
from collections.abc import Iterable

from .primary_clocks import _WORD, PrimaryClock, _literal, _number

_QUERY = rf"\[get_(?P<kind>port|pin|net|clock)s\s+(?:-quiet\s+)?(?P<object>{_WORD})\]"
_TOKEN = re.compile(rf"(?:{_QUERY}|{_WORD})(?=\s|;|$)\s*")
_VALUES = {
    "-name",
    "-source",
    "-master_clock",
    "-divide_by",
    "-multiply_by",
    "-duty_cycle",
    "-edges",
    "-edge_shift",
    "-comment",
}
_QUERIES = {"-source": ("port", "pin"), "-master_clock": ("clock",), "target": ("port", "pin")}
_FLAGS = {"-add", "-invert", "-preinvert", "-combinational"}
_MODES = ("-divide_by", "-multiply_by", "-edges", "-combinational")
_REQUIRES = {"-edge_shift": "-edges", "-duty_cycle": "-multiply_by", "-add": "-master_clock"}


def generated_clock_periods(
    text: str, primary: Iterable[PrimaryClock]
) -> tuple[tuple[str, float], ...]:
    """Name and period (ns) of each generated clock, in declaration order."""
    primary = tuple(primary)
    periods = {clock.name: clock.period for clock in primary}
    high_times = {
        clock.name: clock.waveform[1] - clock.waveform[0] if clock.waveform else clock.period / 2
        for clock in primary
    }
    edge_counts = dict.fromkeys(periods, 2)  # Waveform edges per period.
    # Object name -> kind and name of each clock on it: a port and a pin may share a name.
    sources: dict[str, list[tuple[str, str]]] = {}
    for clock in primary:
        sources.setdefault(clock.target, []).append((clock.source_kind, clock.name))
    generated = []
    for number, raw in enumerate(re.sub(r"\\\r?\n[ \t]*", " ", text).splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        prefix = f"generated_clocks line {number}"
        options, kind, targets = _options(line, prefix)
        name = options.get("-name", "")
        if not name or any(char.isspace() for char in name):
            raise ValueError(f"{prefix}: -name must be one nonempty literal name")
        if name in periods:
            raise ValueError(f"{prefix}: duplicate clock name {name!r}")
        source = options.get("-source", "")
        if not source or any(char.isspace() or char in "*?" for char in source):
            raise ValueError(f"{prefix}: -source must be one literal port or pin")
        master = options.get("-master_clock", "")
        if not master:
            candidates = _clocks_on(sources, kind, source, prefix) or list(periods)
            if len(candidates) > 1:
                raise ValueError(
                    f"{prefix}: the master of {source!r} is ambiguous "
                    f"({', '.join(candidates)}); name one with -master_clock"
                )
            master = "".join(candidates)
        if master not in periods:
            raise ValueError(
                f"{prefix}: no clock found for {master or source!r}; "
                "name a clock declared above with -master_clock"
            )
        try:
            period = _period(options, periods[master], edge_counts[master], high_times.get(master))
        except ValueError as exc:
            raise ValueError(f"{prefix}: {exc}") from exc
        periods[name] = period
        edges = options.get("-edges", "").split()
        edge_counts[name] = len(edges) - 1 if edges else edge_counts[master]
        for kind, target in dict.fromkeys(targets):
            if any(char in "*?" for char in target):
                raise ValueError(f"{prefix}: {target!r} must be a literal port or pin")
            existing = _clocks_on(sources, kind, target, prefix)
            if existing and "-add" not in options:
                # The engines would delete the earlier clock.
                raise ValueError(
                    f"{prefix}: {target!r} already has clock {existing[0]!r}; use -add to keep both"
                )
            sources.setdefault(target, []).append((kind, name))
        generated.append((name, period))
    return tuple(generated)


def _clocks_on(
    sources: dict[str, list[tuple[str, str]]], kind: str, name: str, prefix: str
) -> list[str]:
    """Clocks on an object; "auto" is a bare name, which can be the port or the pin."""
    found = [item for item in sources.get(name, []) if kind == item[0] or "auto" in (kind, item[0])]
    if kind == "auto" and {"port", "pin"} <= {item[0] for item in found}:
        raise ValueError(
            f"{prefix}: {name!r} is both a port and a pin; select one with get_ports or get_pins"
        )
    return [clock for _, clock in found]


def _options(line: str, prefix: str) -> tuple[dict[str, str], str, list[tuple[str, str]]]:
    """Option values, the kind of the -source object, and the kind and name of each target."""
    command, _, rest = line.partition(" ")
    options: dict[str, str] = {}
    source_kind = "auto"
    targets: list[tuple[str, str]] = []
    position = 0
    rest = rest.strip()
    pending = ""
    while match := _TOKEN.match(rest, position):
        position = match.end()
        word = _literal(match["object"] or match.group().strip())
        kind = match["kind"] or "auto"
        if kind != "auto" and kind not in _QUERIES.get(pending or "target", ()):
            raise ValueError(f"{prefix}: {pending or 'target'} cannot be a get_{kind}s query")
        if pending:
            options[pending] = word
            if pending == "-source":
                source_kind = kind
            pending = ""
        elif kind != "auto" or not word.startswith("-"):
            targets.extend((kind, name) for name in word.split())
        elif word in _VALUES:
            if word in options:
                raise ValueError(f"{prefix}: duplicate {word}")
            pending = word
        elif word in _FLAGS:
            options[word] = ""
        else:
            raise ValueError(f"{prefix}: unknown option {word}")
    if (
        command != "create_generated_clock"
        or pending
        or not targets
        or not re.fullmatch(r"(?:;\s*(?:#.*)?)?", rest[position:])
    ):
        raise ValueError(
            f"{prefix}: expected create_generated_clock -name NAME -source SOURCE "
            "-divide_by N [get_pins PIN]; "
            "use literal values and one command per line, not Tcl expressions"
        )
    return options, source_kind, targets


def _period(
    options: dict[str, str], master_period: float, master_edges: int, high_time: float | None
) -> float:
    modes = [key for key in _MODES if key in options]
    if len(modes) != 1:
        raise ValueError("use exactly one of -divide_by, -multiply_by, -edges or -combinational")
    mode = modes[0]
    for option, needed in _REQUIRES.items():
        if option in options and needed not in options:
            raise ValueError(f"{option} requires {needed}")
    if "-invert" in options and ("-preinvert" in options or mode == "-edges"):
        raise ValueError("-invert cannot be used with -preinvert or -edges")
    if "-duty_cycle" in options and not 0 < _number(options["-duty_cycle"]) < 100:
        raise ValueError("-duty_cycle must be between 0 and 100")
    if mode == "-combinational":
        return master_period
    if mode == "-edges":
        edges = [_finite(edge) for edge in options["-edges"].split()]
        shifts = [_finite(shift) for shift in options.get("-edge_shift", "").split()]
        if len(edges) < 3 or len(edges) % 2 == 0 or (shifts and len(shifts) != len(edges)):
            raise ValueError(
                "-edges needs an odd number of edges, at least three, and one -edge_shift per edge"
            )
        if edges[0] < 1 or any(edge != int(edge) for edge in edges) or edges != sorted(edges):
            raise ValueError("-edges must be increasing positive integers")
        cycles, partial = divmod(edges[-1] - edges[0], master_edges)
        period = cycles * master_period
        if partial:
            if high_time is None:
                raise ValueError("-edges must start and end on the same edge of a generated master")
            starts_high = (edges[0] % 2 == 1) != ("-preinvert" in options)
            period += high_time if starts_high else master_period - high_time
        if shifts:
            period += shifts[-1] - shifts[0]
    else:
        factor = _finite(options[mode])
        if factor < 1 or factor != int(factor):
            raise ValueError(f"{mode} must be a positive integer")
        period = master_period * factor if mode == "-divide_by" else master_period / factor
    if not math.isfinite(period) or period <= 0:
        raise ValueError("the generated period must be finite and positive")
    return period


def _finite(value: str) -> float:
    number = _number(value)
    if not math.isfinite(number):
        raise ValueError(f"{value} is not a finite number")
    return number
