"""Publish the physical input of post-route LEC as an independent view artifact.

LEC remains a netlist proof. This export neither changes its verdict nor becomes
a physical flow input; it provides a saved view of the design that was checked.
"""

from chipcompiler.data.flow.controls import skip_display_plots_requested
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.geometry_dedup import deduplicate_step_geometry
from chipcompiler.tools.ecc.headless import headless_requested, save_headless
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.runner import create_db_engine
from chipcompiler.utility.path import require_path


def save_checked_layout(
    workspace: Workspace, step: WorkspaceStep, module: ECCToolsModule | None = None
) -> bool:
    if not step.input.def_:
        return False
    view = build_step(
        workspace,
        step.name,
        input_def=step.input.def_,
        input_verilog=None,
        tool=step.tool,
        step_directory=step.directory,
    )
    if view.output.geometry is None:
        return False
    from chipcompiler.utility.compressed_io import link_or_copy_atomic

    from .ecc.geometry_reuse import publish_reused_geometry

    owned = module is None
    try:
        lazy = headless_requested(workspace)
        if not lazy:
            (view.output.geometry / "headless.json").unlink(missing_ok=True)
        if not lazy and publish_reused_geometry(workspace, view):
            link_or_copy_atomic(step.input.def_, require_path(view.output.def_, "checked DEF"))
            return True
        if module is None:
            module = create_db_engine(workspace, view)
        if module is None:
            raise ValueError("Cannot load the checked physical input")
        if not module.def_save(def_path=require_path(view.output.def_, "checked DEF")):
            raise ValueError("Checked DEF export failed")
        skip_thumbnail = skip_display_plots_requested(workspace)
        if lazy:
            return save_headless(view, module, None, None, skip_thumbnail=skip_thumbnail)
        geometry_dir = view.output.geometry
        if not module.geometry_snapshot_save(
            output_dir=geometry_dir,
            thumbnail_path=None if skip_thumbnail else view.output.image,
        ):
            raise ValueError("Geometry export failed")
        if not require_path(view.output.geometry_manifest, "checked geometry manifest").is_file():
            raise ValueError("Geometry manifest is missing")
        deduplicate_step_geometry(geometry_dir, workspace.directory)
        return True
    except Exception as error:
        workspace.logger.warning("Post-route LEC layout unavailable: %s", error)
        return False
    finally:
        if owned and module is not None:
            module.close()
