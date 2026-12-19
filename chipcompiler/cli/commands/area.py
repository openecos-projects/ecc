import json
import math
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from chipcompiler.cli.core.options import JsonOption


def area_estimate(
    *,
    project: Annotated[Path, typer.Option(exists=True, file_okay=False, resolve_path=True)],
    profile: Annotated[str, typer.Option()] = "fast-estimate-v1",
    top: Annotated[str | None, typer.Option()] = None,
    clock: Annotated[str | None, typer.Option()] = None,
    frequency_mhz: Annotated[float | None, typer.Option()] = None,
    no_clock: Annotated[bool, typer.Option("--no-clock")] = False,
    output_dir: Annotated[Path | None, typer.Option(file_okay=False)] = None,
    max_single_mem_kibit: Annotated[int, typer.Option(min=0)] = 32,
    max_total_mem_kibit: Annotated[int, typer.Option(min=0)] = 64,
    max_expanded_ff_bits: Annotated[int, typer.Option(min=0)] = 50000,
    json_output: JsonOption = False,
) -> None:
    """Estimate mapped standard-cell area using Yosys without creating a workspace."""
    from chipcompiler.cli.command_handlers.area import PROFILE, Limits, estimate

    if profile != PROFILE:
        raise typer.BadParameter(f"Only {PROFILE} is supported")
    if no_clock and clock:
        raise typer.BadParameter("--clock and --no-clock are mutually exclusive")
    if frequency_mhz is not None and (not math.isfinite(frequency_mhz) or frequency_mhz <= 0):
        raise typer.BadParameter("--frequency-mhz must be positive and finite")
    limits = Limits(max_single_mem_kibit, max_total_mem_kibit, max_expanded_ff_bits)
    try:
        output = output_dir or Path(tempfile.mkdtemp(prefix="ecc-measurement-"))
        result = estimate(project, output, top, clock, frequency_mhz, limits, no_clock=no_clock)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        from chipcompiler.cli.rendering.render import stream_text

        area = result["mappedStdCellAreaUm2"]
        typer.echo(stream_text(f"{result['status']}  {area} µm²  {output / 'measurement.json'}"))
    if result["status"] in ("failed", "resource_limit"):
        raise typer.Exit(1)
