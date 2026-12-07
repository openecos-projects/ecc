"""Translate the cloud's VCD projection to the shared inspection result."""

from collections.abc import Iterator

from ecc_agent.mcp.registry import Arguments
from ecc_agent.tools.vcd import (
    MAX_SIGNALS,
    MAX_TRANSITIONS,
    Change,
    Signal,
    summarize,
    waveform_limits,
)

from .client import CloudClient


def waveform_inspect(client: CloudClient, path: str, sim_id: str, args: Arguments) -> Arguments:
    max_signals, max_transitions = waveform_limits(args)
    if (
        any(args.get(key) for key in ("signals", "startTime", "focusAnomalies"))
        or "endTime" in args
    ):
        max_signals, max_transitions = MAX_SIGNALS, MAX_TRANSITIONS
    data = client.request(
        "GET",
        path,
        query={
            "maxSignals": max_signals,
            "maxTransitions": max_transitions,
        },
    )
    signals = [
        Signal(row["id"], row["fullPath"], row["width"], row["kind"]) for row in data["signals"]
    ]

    def changes() -> Iterator[Change]:
        for signal in signals:
            for change in data["changesBySignalId"].get(signal.code, []):
                yield signal.code, change["time"], change["value"]

    return summarize(
        f"simulation:{sim_id}",
        data.get("timescale"),
        signals,
        changes,
        args,
        end_time=data.get("endTime", 0),
        truncated=data.get("truncated", False),
    )
