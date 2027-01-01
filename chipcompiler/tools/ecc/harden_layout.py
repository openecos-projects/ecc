"""Publish the optional final layout view independently of Harden deliverables."""

from chipcompiler.data.flow.controls import skip_display_plots_requested
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.geometry_dedup import deduplicate_step_geometry
from chipcompiler.tools.ecc.headless import headless_requested
from chipcompiler.tools.ecc.module import ECCToolsModule


def save_harden_layout(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule) -> None:
    manifest = step.output.geometry_manifest
    if manifest is None or step.output.geometry is None:
        return
    from .geometry_reuse import publish_reused_geometry

    try:
        manifest.with_name("headless.json").unlink(missing_ok=True)
        if publish_reused_geometry(workspace, step):
            return
        # Do not present an earlier run's view if this export fails.
        manifest.unlink(missing_ok=True)
        if step.output.image is not None:
            step.output.image.unlink(missing_ok=True)
        # Harden has no design DEF from which a lazy view could be reconstructed.
        if headless_requested(workspace):
            return
        saved = ecc_module.geometry_snapshot_save(
            output_dir=step.output.geometry,
            thumbnail_path=None if skip_display_plots_requested(workspace) else step.output.image,
        )
        if not saved or not manifest.is_file():
            raise RuntimeError("geometry snapshot was not published")
        deduplicate_step_geometry(step.output.geometry, workspace.directory)
    except Exception as error:
        workspace._runtime_publication_degraded = True
        workspace.logger.warning("Harden layout view unavailable: %s", error)
