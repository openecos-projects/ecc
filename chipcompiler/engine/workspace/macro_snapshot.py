"""Publish macro_placement layout artifacts under the workspace transaction lock."""

from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory

from chipcompiler.data.flow.controls import geometry_snapshot_codec
from chipcompiler.data.flow.document import load_flow_document
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.workspace.macro_location import macro_placements

from .lifecycle import WorkspaceLifecycleError


def _output(target, steps):
    for row in steps:
        if row.get("name") == "macro_placement":
            return target / recorded_step_directory(row) / "output"
    return None


def macro_snapshot_paths(target):
    # This iterator must be consumed under the lock, after crash recovery.
    output = _output(target, load_flow_document(target / "home/flow.json").get("steps", []))
    if output is not None and (output / "design.edb").exists():
        yield output / "design.edb"
        yield output / "thumbnail.png"
        yield from output.glob("*.def.gz")


def publish_macro_snapshot(workspace, previous_names):
    from chipcompiler.tools.chip_viewer import render_thumbnail

    from .edit.worker import run_worker

    output = _output(Path(workspace.directory), workspace.flow.steps())
    if output is None or not (output / "design.edb").exists():
        return False  # Legacy workspaces publish the Tcl handoff alone.
    placements = macro_placements(workspace)
    if previous_names.difference(entry["instance"] for entry in placements):
        raise WorkspaceLifecycleError(
            "step_output_invalid",
            "Removing fixed macros requires rerunning macro_placement from its input snapshot",
        )
    source = output / "design.edb"
    image = output / "thumbnail.png"
    layout = output / f"{workspace.design.name}_macro_placement.def.gz"
    if layout.parent != output:
        raise WorkspaceLifecycleError("step_output_invalid", "Invalid macro placement DEF path")
    request = {
        "action": "publish_macros",
        "source": str(source),
        "placements": placements,
        "codec": geometry_snapshot_codec(workspace),
        "export_def": layout.is_file(),
    }
    try:
        with TemporaryDirectory(dir=output) as directory:
            stage = Path(directory)
            result = run_worker(request, stage)
            if not result["changed"]:
                return False
            bundle = stage / "design.edb"
            thumbnail = stage / "thumbnail.png"
            if image.exists():
                if render_thumbnail(bundle, thumbnail):
                    thumbnail.replace(image)
                else:
                    image.unlink()
            if request["export_def"]:
                (stage / "layout.def.gz").replace(layout)
            bundle.replace(source)
            return True
    except (RuntimeError, OSError, ValueError, SubprocessError) as exc:
        raise WorkspaceLifecycleError("step_output_invalid", f"Macro snapshot: {exc}") from exc
