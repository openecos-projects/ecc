"""Publish the layout artifacts owned by a physical step."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data.flow.options import geometry_snapshot_codec

from .clock_tree import clock_tree_stage_for_step


def save_eccdb_snapshot(workspace, step, module) -> bool:
    output = step.output
    if output.db is None:
        raise ValueError(f"EccDB snapshot output is not configured for {step.name}")
    destination = Path(output.db)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        staged = Path(stack.enter_context(TemporaryDirectory(dir=destination.parent)))
        bundle = staged / destination.name
        if clock_tree_stage_for_step(workspace, step.name) is None:
            clear = getattr(module, "clear_clock_tree", None)
            if callable(clear):
                clear()
        if module.save_data(bundle, codec=geometry_snapshot_codec(workspace)) is False:
            return False
        image = Path(output.image) if output.image else None
        if image is not None:
            image.parent.mkdir(parents=True, exist_ok=True)
            image_scratch = Path(stack.enter_context(TemporaryDirectory(dir=image.parent)))
            thumbnail = image_scratch / image.name
            module.render_thumbnail_png(thumbnail)
            bundle.replace(destination)
            thumbnail.replace(image)
        else:
            bundle.replace(destination)
            (destination.parent / "thumbnail.png").unlink(missing_ok=True)
    return True
