"""Publish the layout artifacts owned by a physical step."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data import SkippableStepEnum, StepEnum
from chipcompiler.data.flow.options import geometry_snapshot_codec
from chipcompiler.data.step.directories import step_directory_for_tool

from .clock_tree import clock_tree_stage_for_step

LEGACY_SNAPSHOT_STEPS = frozenset(
    {
        StepEnum.PRE_FLOORPLAN.value,
        StepEnum.MACRO_PLACEMENT.value,
        StepEnum.POST_FLOORPLAN.value,
        StepEnum.PLACEMENT.value,
        SkippableStepEnum.DIFF_OPT.value,
        StepEnum.DIFF_SIZING.value,
        StepEnum.CTS.value,
        SkippableStepEnum.TIMING_OPT.value,
        StepEnum.LEGALIZATION.value,
        StepEnum.ROUTING.value,
        StepEnum.DRC.value,
        StepEnum.LVS.value,
        StepEnum.FILLER.value,
        StepEnum.RCX.value,
        StepEnum.STA.value,
        StepEnum.DEFVIEW.value,
    }
)


def publish_snapshot(workspace, step, module, *, clock_tree_graph=None) -> bool:
    output = step.output
    if getattr(module, "eccdb_database", None) is not None:
        destination = Path(output.db)
        with TemporaryDirectory(dir=destination.parent) as scratch:
            staged = Path(scratch)
            bundle = staged / destination.name
            module.save_data(bundle, codec=geometry_snapshot_codec(workspace))
            if output.image:
                thumbnail = staged / output.image.name
                module.render_thumbnail_png(thumbnail)
                thumbnail.replace(output.image)
            bundle.replace(destination)
        if step.name == StepEnum.FILLER.value:
            # The Agent terminal reader also addresses the pre-numbering step path.
            terminal_dir = step_directory_for_tool(step.name, step.tool)
            terminal = Path(workspace.directory) / terminal_dir / "output" / destination.name
            if terminal != destination:
                terminal.parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=terminal.parent) as scratch:
                    link = Path(scratch) / terminal.name
                    os.link(destination, link)
                    link.replace(terminal)
    elif step.name not in LEGACY_SNAPSHOT_STEPS:
        return True

    if output.geometry is None:
        return True
    if step.name == StepEnum.DEFVIEW.value:
        saved = module.geometry_snapshot_save(
            output_dir=output.geometry, thumbnail_path=output.image
        )
    else:
        saved = module.geometry_snapshot_save(
            output_dir=output.geometry,
            thumbnail_path=output.image,
            include_drc=step.name == StepEnum.DRC.value,
            clock_tree_stage=clock_tree_stage_for_step(workspace, step.name),
            clock_tree_graph=clock_tree_graph,
        )
    if not saved or output.geometry_manifest is None or not output.geometry_manifest.is_file():
        workspace.logger.error("Geometry snapshot manifest is missing for %s", step.name)
        return False
    return True
