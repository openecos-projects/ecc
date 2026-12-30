"""Defview step: read the PDK LEFs plus the design DEF and export geometry.

The step performs no physical-design operation; it exists so a DEF-only
workspace can be opened in Chip Viewer through the regular flow machinery
(the engine resolves the first step's DEF input from the workspace origin).
"""

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.module import ECCToolsModule


def run_defview(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None, *, get_eda_instance
) -> bool:
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        workspace.logger.error(
            "defview failed to load design inputs; a readable DEF input is required"
        )
        return False

    ecc_module.def_save(def_path=step.output.def_ or "")

    from ..snapshot import save_eccdb_snapshot

    return save_eccdb_snapshot(workspace, step, ecc_module)
