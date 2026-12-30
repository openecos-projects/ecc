"""Correct native whole-MHz rounding before publishing a failing setup check."""

import json
import math
import re
from collections.abc import Sequence
from pathlib import Path

from chipcompiler.analysis.qor.sta import read_sta_timing_paths
from chipcompiler.data.artifacts.names import STA_TIMING_PATHS_FILENAME
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sdc import (
    NO_CLOCK_VIRTUAL_CLOCK,
    is_generated_sdc,
    no_clock_budget,
)
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.utility.file import write_text_atomic
from chipcompiler.utility.json import finite_number, json_read

_NON_CLOCK_GROUPS = {"default", "**async_default**", "**clock_gating_default**"}
_LIBERTY_CHUNK_BYTES = 65536
_LIBERTY_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_LIBERTY_CELL = re.compile(r"\bcell\s*\(")
_LIBERTY_TIME_UNIT = re.compile(r'\btime_unit\s*:\s*(?:"([^"]+)"|([^\s;{}]+))')
_LIBERTY_TIME_SCALES = {"1ns": 1.0, "1ps": 1e-3, "1fs": 1e-6}


def _read_liberty_header(path: Path) -> str | None:
    """Read the library header up to the first cell definition."""
    chunks: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as stream:
            while chunk := stream.read(_LIBERTY_CHUNK_BYTES):
                chunks.append(chunk)
                text = _LIBERTY_COMMENTS.sub(" ", "".join(chunks))
                if match := _LIBERTY_CELL.search(text):
                    return text[: match.start()]
    except OSError:
        return None
    return _LIBERTY_COMMENTS.sub(" ", "".join(chunks))


def _liberty_time_scale_ns(liberty_files: Sequence[str | Path]) -> float | None:
    """Return the shared explicit Liberty time unit in ns, or None when unconfirmed."""
    if not liberty_files:
        return 1.0
    scales: set[float] = set()
    for raw_path in liberty_files:
        header = _read_liberty_header(Path(raw_path))
        if header is None:
            return None
        matches = list(_LIBERTY_TIME_UNIT.finditer(header))
        if len(matches) != 1:
            return None
        raw_unit = matches[0][1] if matches[0][1] is not None else matches[0][2]
        scale = _LIBERTY_TIME_SCALES.get(re.sub(r"\s+", "", raw_unit).lower())
        if scale is None:
            return None
        scales.add(scale)
    return next(iter(scales)) if len(scales) == 1 else None


def resolve_corner_clock_periods(
    workspace: Workspace,
    sdc_path: Path,
    corner_name: str,
    *,
    has_io_cells: bool,
    liberty_files: Sequence[str | Path] = (),
) -> dict[str, float]:
    """Resolve authoritative clock periods (ns) for ECC-managed scenarios.

    External custom Tcl SDCs can use arbitrary control flow, sourcing, or time
    units that cannot be evaluated safely in Python; preserve native iSTA
    frequencies for those scenarios.
    """
    if not (is_generated_sdc(workspace.pdk.sdc) or is_generated_sdc(sdc_path)):
        return {}
    scale = _liberty_time_scale_ns(liberty_files)
    if scale is None:
        return {}

    data = workspace.parameters.data
    inputs = SdcInputs.from_parameters(data)
    primary = inputs.clocks(data, corner_name)
    periods = {clock.name: clock.period * scale for clock in primary}
    if has_io_cells is False:
        periods.update(
            ("V" + clock.name, clock.period * scale)
            for clock in primary
            if clock.source_kind in ("port", "auto")
        )
    periods.update((name, period * scale) for name, period in inputs.generated_clocks(primary))
    if not primary:
        frequency, _ = no_clock_budget(data.get("frequency_max"))
        periods[NO_CLOCK_VIRTUAL_CLOCK] = (1000.0 / frequency) * scale
    return periods


def _worst_setup_paths(corner: str, path: Path) -> dict[str, dict]:
    timing = read_sta_timing_paths(corner, path)
    worst: dict[str, dict] = {}
    for item in timing.paths if timing else ():
        if item["analysis_type"] != "setup":
            continue
        name = item["path_group"]
        if name not in worst or item["slack_ns"] < worst[name]["slack_ns"]:
            worst[name] = item
    return worst


def _setup_frequency(
    group: dict, setup: dict, worst: dict[str, dict], periods: dict[str, float]
) -> float | None:
    slack = finite_number(setup.get("wns"))
    frequency = finite_number(setup.get("frequency_mhz"))
    if slack is None or slack >= 0 or frequency is None or frequency <= 0:
        return None
    name = group.get("name")
    if not isinstance(name, str):
        return None
    if path := worst.get(name):
        name = path["launch_clock"]
        precise = path["slack_ns"]
        if precise < 0 and abs(precise - slack) <= 0.001:
            slack = precise
    elif name in _NON_CLOCK_GROUPS or len(set(periods.values())) != 1:
        # Groups identify capture clocks; the unexported launch period may differ.
        return None
    period = periods.get(name)
    if period is None:
        return None
    raw = 1000.0 / (period - slack)
    floored = math.floor(raw * 100.0) / 100.0
    return floored if floored > 0 else raw


def normalize_sta_qor_summary(path: Path, corner: str, clock_periods: dict[str, float]) -> None:
    """Keep the group and native first-setup summary in the same atomic update."""
    data = json_read(path)
    groups = data.get("path_groups")
    if not clock_periods or not isinstance(groups, list) or not groups:
        return
    worst = _worst_setup_paths(corner, path.with_name(STA_TIMING_PATHS_FILENAME))
    summary = data.get("summary")
    first_setup = summary.get("setup") if isinstance(summary, dict) else None
    changed = False
    for group in groups:
        if not isinstance(group, dict) or group.get("setup") is None:
            continue
        # iSTA takes the summary frequency from the first non-null setup only.
        summary_setup, first_setup = first_setup, None
        setup = group["setup"]
        if not isinstance(setup, dict):
            continue
        frequency = _setup_frequency(group, setup, worst, clock_periods)
        if frequency is None:
            continue
        if setup["frequency_mhz"] != frequency:
            setup["frequency_mhz"] = frequency
            changed = True
        if (
            isinstance(summary_setup, dict)
            and summary_setup.get("wns") == setup["wns"]
            and summary_setup.get("frequency_mhz") != frequency
        ):
            summary_setup["frequency_mhz"] = frequency
            changed = True
    if changed:
        write_text_atomic(path, json.dumps(data, indent=2) + "\n")
