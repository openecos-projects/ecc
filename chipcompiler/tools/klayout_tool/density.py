"""KLayout dummy fill (``filler.rb``) and metal/FEOL density check (``ics55_density.drc``).

The ``dummy_fill`` and ``density_check`` post-harden step handlers dispatched by
:mod:`chipcompiler.tools.klayout_tool.runner`. Both fail closed by raising.
"""

from pathlib import Path

from chipcompiler.data.types import SkippableStepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.klayout_tool import step_io
from chipcompiler.tools.klayout_tool.rule_check import run_rule_check


def _inspect_filled_gds(gds_path: Path, cell: str) -> dict[str, int]:
    """Verify filled GDS readability, top cell existence, and count fill instances."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds_path))
    top = layout.cell(cell)
    if top is None:
        raise ValueError(f"dummy_fill: top cell {cell!r} not found in filled GDS: {gds_path}")

    counts: dict[str, int] = {}
    for inst in top.each_inst():
        child = layout.cell(inst.cell_index)
        if child is None:
            continue
        name = child.name
        if name.endswith("_DM_FILL"):
            tile_count = sum(sub_inst.size() for sub_inst in child.each_inst()) * inst.size()
            counts[name] = counts.get(name, 0) + tile_count
    return dict(sorted(counts.items()))


def run_dummy_fill(workspace: Workspace, step: EccStep) -> bool:
    """Run KLayout dummy fill (``filler.rb``) without modifying the pre-fill GDS."""
    files = step_io.step_files(step)
    cell = step_io.top_cell(workspace)
    gds = step_io.input_gds(step)
    filler_script = step_io.pdk_file(workspace, "klayout_filler_script")
    if files.output_gds.resolve() == gds.resolve():
        raise ValueError(
            f"{step.name}: output GDS path must differ from pre-fill input GDS: {files.output_gds}"
        )

    options = step_io.step_options(workspace, step.name)
    timeout_s = step_io.positive_int_option(options, "timeout_s", default=3600)
    threads = step_io.positive_int_option(options, "threads", default=1)

    step_io.discard(files.output_gds, files.feature_json)
    step_io.run_batch(
        filler_script,
        {
            "input": str(gds),
            "output": str(files.output_gds),
            "topcell": cell,
            "threads": str(threads),
        },
        files.log,
        timeout_s,
    )
    if not files.output_gds.is_file() or files.output_gds.stat().st_size == 0:
        raise RuntimeError(
            f"{step.name} did not produce a non-empty output GDS: {files.output_gds}"
        )
    try:
        fill_instances_by_cell = _inspect_filled_gds(files.output_gds, cell)
    except BaseException:
        step_io.discard(files.output_gds)
        raise

    step_io.write_step_json(
        workspace,
        step,
        files,
        {
            "input_gds": str(gds),
            "output_gds": files.relative(files.output_gds),
            "script": str(filler_script),
            "fill_instances_by_cell": fill_instances_by_cell,
            "total_fill_instances": sum(fill_instances_by_cell.values()),
        },
    )
    return True


def run_density_check(workspace: Workspace, step: EccStep) -> bool:
    """Run KLayout density check (``ics55_density.drc``) through the shared rule check."""
    deck = step_io.pdk_file(workspace, "klayout_density_deck")
    options = step_io.step_options(workspace, SkippableStepEnum.DENSITY_CHECK.value)
    window_step = step_io.positive_float_option(options, "window_step", default=50.0)
    timeout_s = step_io.positive_int_option(options, "timeout_s", default=3600)
    threads = step_io.positive_int_option(options, "threads", default=1)

    run_rule_check(
        workspace,
        step,
        title="Density Check",
        deck=deck,
        rd_vars={"window_step": f"{window_step:g}", "thr": str(threads)},
        timeout_s=timeout_s,
        extra={"window_step": window_step},
    )
    return True
