"""Publish the optional final layout view independently of Harden deliverables."""

from pathlib import Path

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot


def save_harden_layout(
    workspace: Workspace, step: EccStep, ecc_module: EccDbModule, *, reuse_inputs: bool = False
) -> bool:
    try:
        if step.output.db:
            database = Path(step.output.db)
            database.unlink(missing_ok=True)
            (database.parent / "thumbnail.png").unlink(missing_ok=True)
        if not save_eccdb_snapshot(workspace, step, ecc_module, reuse_inputs=reuse_inputs):
            raise RuntimeError("EccDB snapshot was not published")
        return True
    except Exception as error:
        workspace._runtime_publication_degraded = True
        workspace.logger.warning("Harden layout view unavailable: %s", error)
        return False
