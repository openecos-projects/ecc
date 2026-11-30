"""Publish the layout artifacts owned by a physical step."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data import StepEnum
from chipcompiler.data.flow.options import geometry_snapshot_codec
from chipcompiler.data.step.directories import step_directory_for_tool

from .clock_tree import clock_tree_stage_for_step


def publish_snapshot(workspace, step, module) -> bool:
    output = step.output
    destination = Path(output.db)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        staged = Path(scratch)
        bundle = staged / destination.name
        if clock_tree_stage_for_step(workspace, step.name) is None:
            clear = getattr(module, "clear_clock_tree", None)
            if callable(clear):
                clear()
        if module.save_data(bundle, codec=geometry_snapshot_codec(workspace)) is False:
            return False
        if output.image:
            output.image.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=output.image.parent) as image_scratch:
                thumbnail = Path(image_scratch) / output.image.name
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
    return True
