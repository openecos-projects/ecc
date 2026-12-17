"""KLayout ``.lvsdb`` Layout-vs-Schematic database parser.

Reads ``.lvsdb`` via ``klayout.db.LayoutVsSchematic`` and fails closed when the
database is missing, unreadable, lacks cross-reference data, has no top circuit,
or compared nothing (no layout devices and no layout subcircuit instances).
"""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LvsdbReport:
    """Parsed summary of a KLayout ``.lvsdb`` database."""

    matched: bool
    status: str
    layout_devices: int
    schematic_devices: int
    #: Subcircuit instances; with black-boxed cells these are what LVS compares.
    layout_subcircuits: int
    schematic_subcircuits: int
    layout_nets: int
    schematic_nets: int
    mismatched_circuits: list[str]
    net_mismatches: int
    device_mismatches: int
    pin_mismatches: int
    subcircuit_mismatches: int
    log_messages: list[str]


def _call_or_attr(obj: object, name: str) -> object:
    value = getattr(obj, name, None)
    return value() if callable(value) else value


def _circuit_pair_name(pair: object) -> str:
    first = _call_or_attr(pair, "first")
    second = _call_or_attr(pair, "second")
    first_name = getattr(first, "name", None)
    if first_name:
        return str(first_name)
    second_name = getattr(second, "name", None)
    if second_name:
        return str(second_name)
    return "<unnamed>"


def parse_lvsdb(path: Path | str) -> LvsdbReport:
    """Parse a KLayout ``.lvsdb`` file via ``klayout.db.LayoutVsSchematic``.

    Raises ``ValueError`` if the file is missing, empty, unreadable, lacks
    cross-reference data, or contains no compared circuits.
    """
    report_path = Path(path)
    if not report_path.is_file():
        raise ValueError(f"lvsdb report not found: {report_path}")
    if report_path.stat().st_size == 0:
        raise ValueError(f"lvsdb report is empty: {report_path}")

    import klayout.db as db

    lvs = db.LayoutVsSchematic()
    try:
        lvs.read(str(report_path))
    except Exception as exc:
        raise ValueError(f"failed to read lvsdb {report_path}: {exc}") from exc

    xref = lvs.xref()
    if xref is None:
        raise ValueError(f"lvsdb has no cross-reference data: {report_path}")

    match_status_ints = {
        db.NetlistCrossReference.Status.Match.to_i(),
        db.NetlistCrossReference.Status.MatchWithWarning.to_i(),
    }

    def _is_match(status: object) -> bool:
        to_i = getattr(status, "to_i", None)
        code = to_i() if callable(to_i) else status
        return code in match_status_ints

    circuit_pairs = list(xref.each_circuit_pair())
    if not circuit_pairs:
        raise ValueError(f"lvsdb contains no compared circuits: {report_path}")

    layout_devices = 0
    schematic_devices = 0
    layout_subcircuits = 0
    schematic_subcircuits = 0
    subcircuit_mismatches = 0
    layout_nets = 0
    schematic_nets = 0
    net_mismatches = 0
    device_mismatches = 0
    pin_mismatches = 0
    mismatched_circuits: list[str] = []

    for pair in circuit_pairs:
        if not _is_match(_call_or_attr(pair, "status")):
            mismatched_circuits.append(_circuit_pair_name(pair))
        for net_pair in xref.each_net_pair(pair):
            if _call_or_attr(net_pair, "first") is not None:
                layout_nets += 1
            if _call_or_attr(net_pair, "second") is not None:
                schematic_nets += 1
            if not _is_match(_call_or_attr(net_pair, "status")):
                net_mismatches += 1
        for device_pair in xref.each_device_pair(pair):
            if _call_or_attr(device_pair, "first") is not None:
                layout_devices += 1
            if _call_or_attr(device_pair, "second") is not None:
                schematic_devices += 1
            if not _is_match(_call_or_attr(device_pair, "status")):
                device_mismatches += 1
        for pin_pair in xref.each_pin_pair(pair):
            if not _is_match(_call_or_attr(pin_pair, "status")):
                pin_mismatches += 1
        for subcircuit_pair in xref.each_subcircuit_pair(pair):
            if _call_or_attr(subcircuit_pair, "first") is not None:
                layout_subcircuits += 1
            if _call_or_attr(subcircuit_pair, "second") is not None:
                schematic_subcircuits += 1
            if not _is_match(_call_or_attr(subcircuit_pair, "status")):
                subcircuit_mismatches += 1

    log_messages = [str(entry) for entry in lvs.each_log_entry()]
    if layout_devices == 0 and layout_subcircuits == 0:
        matched = False
        status = "NothingCompared"
    elif (
        not mismatched_circuits
        and net_mismatches == 0
        and device_mismatches == 0
        and pin_mismatches == 0
        and subcircuit_mismatches == 0
    ):
        matched = True
        status = "Match"
    else:
        matched = False
        status = "Mismatch"

    return LvsdbReport(
        matched=matched,
        status=status,
        layout_devices=layout_devices,
        schematic_devices=schematic_devices,
        layout_subcircuits=layout_subcircuits,
        schematic_subcircuits=schematic_subcircuits,
        layout_nets=layout_nets,
        schematic_nets=schematic_nets,
        mismatched_circuits=mismatched_circuits,
        net_mismatches=net_mismatches,
        device_mismatches=device_mismatches,
        pin_mismatches=pin_mismatches,
        subcircuit_mismatches=subcircuit_mismatches,
        log_messages=log_messages,
    )
