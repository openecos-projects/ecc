import json
import math
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from chipcompiler.cli.core.options import JsonOption


def timing_estimate(
    *,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False, resolve_path=True)],
    profile: Annotated[str, typer.Option()] = "fast-timing-v1",
    top: Annotated[str | None, typer.Option()] = None,
    clock: Annotated[str | None, typer.Option()] = None,
    frequency_mhz: Annotated[float | None, typer.Option()] = None,
    sdc: Annotated[
        Path | None, typer.Option(exists=True, dir_okay=False, resolve_path=True)
    ] = None,
    top_paths: Annotated[int, typer.Option(min=1)] = 10,
    no_clock: Annotated[bool, typer.Option("--no-clock")] = False,
    output_dir: Annotated[Path | None, typer.Option(file_okay=False)] = None,
    max_single_mem_kibit: Annotated[int, typer.Option(min=0)] = 32,
    max_total_mem_kibit: Annotated[int, typer.Option(min=0)] = 64,
    max_expanded_ff_bits: Annotated[int, typer.Option(min=0)] = 50000,
    json_output: JsonOption = False,
) -> None:
    """Measure mapped area and zero-wireload post-synthesis timing."""
    from chipcompiler.cli.command_handlers.timing import PROFILES, estimate
    from chipcompiler.tools.yosys.area.memory import Limits

    if profile not in PROFILES:
        raise typer.BadParameter(f"Choose one of {', '.join(PROFILES)}")
    if no_clock and clock:
        raise typer.BadParameter("--clock and --no-clock are mutually exclusive")
    if frequency_mhz is not None and (not math.isfinite(frequency_mhz) or frequency_mhz <= 0):
        raise typer.BadParameter("--frequency-mhz must be positive and finite")
    limits = Limits(max_single_mem_kibit, max_total_mem_kibit, max_expanded_ff_bits)
    try:
        output = output_dir or Path(tempfile.mkdtemp(prefix="ecc-measurement-"))
        result = estimate(
            project,
            output,
            profile,
            top,
            clock,
            frequency_mhz,
            sdc,
            top_paths,
            limits,
            no_clock=no_clock,
        )
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        from chipcompiler.cli.rendering.render import stream_text

        area = result["areaMeasurement"]["mappedStdCellAreaUm2"]
        wns = (result["postSynthSta"] or {}).get("setupWnsNs")
        typer.echo(
            stream_text(
                f"{result['status']}  {area} µm²  setup WNS {wns} ns  "
                f"{output / 'timing_measurement.json'}"
            )
        )
    if result["status"] in ("failed", "resource_limit", "sta_failed"):
        raise typer.Exit(1)
