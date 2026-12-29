"""Synthesis evidence published with the mapped netlist."""

from collections.abc import Iterator
from pathlib import Path

from chipcompiler.data.artifacts.names import (
    POST_SYNTHESIS_STA_CORNER,
    STA_POWER_SUMMARY_FILENAME,
    STA_QOR_SUMMARY_FILENAME,
    STA_TIMING_PATHS_FILENAME,
)
from chipcompiler.data.workspace.layout import YosysStep


def reset_netlists(step: YosysStep) -> tuple[Path, ...]:
    """Remove prior final and staged netlists before checking the new invocation's outputs."""
    outputs = tuple(
        Path(path)
        for path in (step.output.verilog, step.output.sim_verilog, step.output.golden_verilog)
        if path
    )
    for target in outputs:
        for path in (target, Path(f"{target}.tmp")):
            if path.is_file():
                path.unlink()
    return outputs


def synthesis_evidence(step: YosysStep) -> Iterator[Path | None]:
    """Include only the structured evidence owned by synthesis in the generation."""
    yield step.checklist.path
    yield step.analysis.qor_metrics
    yield step.analysis.qor_summary
    yield step.analysis.qor_hotspots
    yield step.feature.stat
    if step.feature.dir:
        corner = step.feature.dir / POST_SYNTHESIS_STA_CORNER
        yield corner / STA_QOR_SUMMARY_FILENAME
        yield corner / STA_TIMING_PATHS_FILENAME
        yield corner / STA_POWER_SUMMARY_FILENAME
