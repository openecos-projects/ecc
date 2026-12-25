#!/usr/bin/env python
"""Prepare netlists for the kepler-formal comparison.

kepler-formal reads plain Verilog and requires every instantiated cell to be
modeled by the loaded Liberty libraries. The input transforms live here:

- gzip decompression: physical steps emit ``.v.gz`` netlists; kepler-formal
  has no compressed-input support.
- physical-cell stripping: fillers, taps, endcaps/corners and antenna cells
  have no Boolean function to compare. Their masters come from PDK declarations
  and LEF classes, with legacy name fallbacks for older inputs. Remove them
  only from the comparison copies, never from the physical/LVS netlists.
- empty port-connection stripping: ``.PIN()`` leaves a port unconnected, but
  kepler-formal rejects it when the Liberty model does not declare that pin
  (common on power/ground pad cells). Removing the explicit empty connection
  is semantically identical to omitting it.
- supply-connection stripping: implementation netlists often connect a
  standard cell's ``.VDD(VDD)/.VSS(VSS)`` supply pins, which Liberty models as
  ``pg_pin`` rather than connectable ports. A connection is removed only when
  Liberty declares that pin as a ``pg_pin`` on the instantiated master and the
  connected net is ``VDD`` or ``VSS``. Ordinary module ports with supply-like
  names, and real power-pad pins such as ``.VDD1(PLL_AVDD)``, stay intact. The
  supply transform is applied symmetrically to golden and gate netlists because
  either side may contain the same cell-level supply connectivities.

Digests for the result contract are always taken on the ORIGINAL inputs, so
stale-proof checks stay meaningful; only the YAML handed to kepler-formal
points at the prepared copies.
"""

import gzip
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

from chipcompiler.utility.file import write_text_atomic

# Industry-conventional physical-only tokens; they cover the PDK filler lists
# (FILLER<width>...), prefixed IO fillers (P65_1233_FILLER50), IO corners
# (P65_1233_CORNER), plus tap and decap cells that no Liberty models.
_PHYSICAL_CELL_PREFIXES = ("FILLER", "FILLTAP", "FILLCAP", "CORNER")

# Only inspect the macro header: a PIN's PORT can also declare CLASS CORE.
_LEF_MACRO_HEADER = re.compile(r"\bMACRO\s+(\S+)(.*?)(?=\b(?:PIN|OBS|END)\b)", re.DOTALL)
_LEF_PHYSICAL_CLASS = re.compile(
    r"\bCLASS\s+(?:CORE\s+(?:SPACER|WELLTAP|ANTENNACELL)|PAD\s+SPACER|"
    r"ENDCAP(?:\s+[A-Z]+)?)\s*;"
)

_INSTANCE_NAME = r"(?:\\[^\s]+(?=\s)|[A-Za-z_][A-Za-z0-9_$]*)"
_INSTANCE_LINE = rf"^\s*(?:%s)\s+{_INSTANCE_NAME}\s*\([^;]*\)\s*;[ \t]*$"

# These patterns target instance text in netlists prepared for LEC. String and
# comment literals are not semantic inputs to the comparison, but callers
# should keep the transforms narrowly scoped if these files gain another use.
_SUPPLY_NET = r"(?:VDD|VSS)"
_SUPPLY_CONN_HINT = re.compile(rf"\(\s*{_SUPPLY_NET}\s*\)")
_VERILOG_INSTANCE = re.compile(
    rf"\b(?P<master>[A-Za-z_][A-Za-z0-9_$]*)\s+"
    rf"(?:#\s*\([^;]*?\)\s*)?"
    rf"(?P<instance>{_INSTANCE_NAME})\s*"
    rf"\((?P<connections>[^;]*?)\)\s*;"
)


def physical_cell_names(pdk) -> set[str]:
    """Physical-only masters declared by the workspace PDK and its LEFs."""
    names = set()
    for attr in ("fillers",):
        values = getattr(pdk, attr, None) or []
        names.update(str(value) for value in values)
    for attr in ("tap_cell", "end_cap"):
        value = getattr(pdk, attr, None)
        if value:
            names.add(str(value))
    for path in getattr(pdk, "lefs", ()):
        text = Path(path).read_text(encoding="utf-8")
        # Ignore comments and quoted property values, not cell-name prefixes.
        text = re.sub(r'"(?:\\.|[^"\\])*"|#[^\n]*', "", text)
        names.update(
            name
            for name, header in _LEF_MACRO_HEADER.findall(text)
            if _LEF_PHYSICAL_CLASS.search(header)
        )
    return names


_LIBERTY_STRING = rb'"[^"\\]*(?:\\.[^"\\]*)*"'
_LIBERTY_COMMENT_OR_STRING = re.compile(
    rb"(" + _LIBERTY_STRING + rb")|/\*(?:.*?\*/|.*)|//[^\n]*", re.DOTALL
)
# Check the leading word boundary in Python so the regex can skip directly to
# a possible token start (a quote, brace, 'c' or 'p').
_LIBERTY_IDENT_BYTES = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_LIBERTY_TOKEN = re.compile(
    _LIBERTY_STRING
    + rb"|cell\s*\(\s*(?P<cell>[^)]+?)\s*\)\s*\{"
    + rb"|pg_pin\s*\(\s*(?P<pg_pin>[^)]+?)\s*\)\s*\{"
    + rb"|[{}]",
    re.DOTALL,
)
_LIBERTY_CACHE_SCHEMA = 1
_SupplyPins = tuple[tuple[str, tuple[str, ...]], ...]


def _parse_liberty_supply_pins(data: bytes) -> _SupplyPins:
    if b"pg_pin" not in data:
        return ()
    if b"/*" in data or b"//" in data:
        data = _LIBERTY_COMMENT_OR_STRING.sub(lambda m: m[1] or b" ", data)

    cells: dict[str, set[str]] = {}
    current_cell: str | None = None
    pending_pins: set[str] = set()
    depth = cell_depth = 0
    for match in _LIBERTY_TOKEN.finditer(data):
        start = match.start()
        if data[start] == ord('"'):
            continue
        if data[start] == ord("}"):
            # Never publish pins from a truncated cell, even if its pg_pin groups closed.
            if current_cell is not None and depth == cell_depth:
                if pending_pins:
                    cells.setdefault(current_cell, set()).update(pending_pins)
                    pending_pins.clear()
                current_cell = None
            if depth:
                depth -= 1
            continue

        # All other tokens open a group, including suffix matches such as test_cell.
        depth += 1
        group = match.lastgroup
        if group is None or (start > 0 and data[start - 1] in _LIBERTY_IDENT_BYTES):
            continue
        name = match[group].strip().strip(b'"').decode("utf-8", errors="ignore")
        if group == "cell" and current_cell is None:
            current_cell = name
            cell_depth = depth
        elif group == "pg_pin" and current_cell is not None:
            pending_pins.add(name)

    return tuple((cell, tuple(sorted(pins))) for cell, pins in sorted(cells.items()))


def _supply_pin_cache_dir() -> Path | None:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    try:
        base = Path(xdg) if xdg else Path.home() / ".cache"
    except RuntimeError:
        return None
    return base / "ecc" / "liberty_supply_pins"


def _read_supply_pin_cache(path: Path, fingerprint: dict[str, str | int]) -> _SupplyPins | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or any(
        type(payload.get(key)) is not type(value) or payload[key] != value
        for key, value in fingerprint.items()
    ):
        return None
    cells = payload.get("cells")
    if not isinstance(cells, dict):
        return None
    result: list[tuple[str, tuple[str, ...]]] = []
    for cell, pins in cells.items():
        if (
            not isinstance(cell, str)
            or not isinstance(pins, list)
            or not all(isinstance(pin, str) for pin in pins)
        ):
            return None
        result.append((cell, tuple(pins)))
    return tuple(result)


@lru_cache(maxsize=64)
def _cached_file_supply_pins(
    resolved: str,
    dev: int,
    ino: int,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
    cache_dir: str | None,
) -> _SupplyPins:
    if cache_dir is None:
        return _parse_liberty_supply_pins(Path(resolved).read_bytes())

    fingerprint: dict[str, str | int] = {
        "schema_version": _LIBERTY_CACHE_SCHEMA,
        "path": resolved,
        "dev": dev,
        "ino": ino,
        "size": size,
        "mtime_ns": mtime_ns,
        "ctime_ns": ctime_ns,
    }
    key = f"v{_LIBERTY_CACHE_SCHEMA}:{resolved}".encode()
    cache_path = Path(cache_dir) / f"{hashlib.sha256(key).hexdigest()[:24]}.json"
    cached = _read_supply_pin_cache(cache_path, fingerprint)
    if cached is not None:
        return cached

    pins = _parse_liberty_supply_pins(Path(resolved).read_bytes())
    with suppress(OSError):
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {**fingerprint, "cells": dict(pins)}
        write_text_atomic(cache_path, json.dumps(payload, separators=(",", ":")))
    return pins


def liberty_supply_pins(paths: Iterable[str | Path] | None) -> dict[str, set[str]]:
    """Map each Liberty cell to the pins explicitly declared as ``pg_pin``."""
    cache_dir = _supply_pin_cache_dir()
    cells: dict[str, set[str]] = {}
    for path in paths or ():
        if not path:
            continue
        try:
            resolved = Path(path).resolve()
            st = resolved.stat()
        except (OSError, RuntimeError):  # Python 3.11 raises RuntimeError for symlink loops.
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            file_pins = _cached_file_supply_pins(
                str(resolved),
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mtime_ns,
                st.st_ctime_ns,
                str(cache_dir) if cache_dir is not None else None,
            )
        except OSError:
            continue
        for cell, pins in file_pins:
            cells.setdefault(cell, set()).update(pins)
    return cells


def _strip_pattern(physical_cells: set[str]) -> re.Pattern:
    """Instance-line pattern for the given masters plus prefix fallbacks."""
    masters = sorted(
        name for name in physical_cells if not name.startswith(_PHYSICAL_CELL_PREFIXES)
    )
    # A leading ``name_`` segment admits PDK-prefixed physical cells such as
    # ``P65_1233_FILLER50`` without matching unrelated functional names.
    prefixes = [f"[A-Za-z0-9_$]*_{prefix}\\S*|{prefix}\\S*" for prefix in _PHYSICAL_CELL_PREFIXES]
    alternatives = [*(re.escape(name) for name in masters), *prefixes]
    return re.compile(_INSTANCE_LINE % "|".join(alternatives), re.MULTILINE)


def _connection_patterns(connection: str) -> tuple[re.Pattern[str], ...]:
    # Match the preceding comma first, then a following comma, then a lone port.
    return (
        re.compile(rf",\s*(?:{connection})"),
        re.compile(rf"(?:{connection})\s*,\s*"),
        re.compile(rf"(?:{connection})\s*(?=\)|\Z)"),
    )


_EMPTY_PORT_PATTERNS = _connection_patterns(r"\.\s*[A-Za-z_]\w*\s*\(\s*\)")


def _strip_connections(text: str, patterns: tuple[re.Pattern[str], ...]) -> tuple[str, int]:
    """Remove named-port connections, keeping the surrounding commas valid."""
    count = 0
    for pattern in patterns:
        text, replacements = pattern.subn("", text)
        count += replacements
    return text, count


def _strip_supply_connections(text: str, supply_pins: Mapping[str, set[str]]) -> tuple[str, int]:
    if not supply_pins or not _SUPPLY_CONN_HINT.search(text):
        return text, 0
    patterns_by_pins: dict[frozenset[str], tuple[re.Pattern[str], ...]] = {}
    count = 0

    def replace(match: re.Match) -> str:
        nonlocal count
        pins = supply_pins.get(match.group("master"))
        if not pins:
            return match.group(0)
        key = frozenset(pins)
        patterns = patterns_by_pins.get(key)
        if patterns is None:
            alternatives = "|".join(re.escape(pin) for pin in sorted(key))
            patterns = _connection_patterns(rf"\.\s*(?:{alternatives})\s*\(\s*{_SUPPLY_NET}\s*\)")
            patterns_by_pins[key] = patterns
        connections, removed = _strip_connections(match.group("connections"), patterns)
        if removed == 0:
            return match.group(0)
        count += removed
        original = match.group(0)
        start = match.start("connections") - match.start()
        end = match.end("connections") - match.start()
        return original[:start] + connections + original[end:]

    return _VERILOG_INSTANCE.sub(replace, text), count


def prepare_netlist(
    source: Path | str,
    target: Path | str,
    physical_cells: set[str],
    supply_pins: Mapping[str, set[str]] | None = None,
) -> Path:
    """Return a kepler-formal-readable path for *source*, writing *target* only
    when a transform (decompression, physical-cell strip, or empty-port strip)
    is needed."""
    source = Path(source)
    target = Path(target)

    text = None
    if source.suffix == ".gz":
        with gzip.open(source, "rt", encoding="utf-8", errors="ignore") as handle:
            text = handle.read()

    if text is None:
        text = source.read_text(encoding="utf-8", errors="ignore")

    stripped, physical_count = _strip_pattern(physical_cells).subn("", text)
    stripped, empty_port_count = _strip_connections(stripped, _EMPTY_PORT_PATTERNS)
    stripped, supply_count = _strip_supply_connections(stripped, supply_pins or {})
    if (
        physical_count == 0
        and empty_port_count == 0
        and supply_count == 0
        and source.suffix != ".gz"
    ):
        return source

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(stripped, encoding="utf-8")
    return target
