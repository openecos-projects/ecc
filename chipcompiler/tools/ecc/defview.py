"""Defview step: read the PDK LEFs plus the design DEF and export geometry.

The step performs no physical-design operation; it exists so a DEF-only
workspace can be opened in Chip Viewer through the regular flow machinery
(the engine resolves the first step's DEF input from the workspace origin).
"""

from chipcompiler.data import EccStep, Workspace
from chipcompiler.tools.ecc.eccdb_module import EccModule
from chipcompiler.tools.ecc.runner import get_eda_instance
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot


def run_defview(workspace: Workspace, step: EccStep, ecc_module: EccModule | None = None) -> bool:
    """Load LEF+DEF inputs and write the step's geometry snapshot."""
    ecc_module = get_eda_instance(workspace=workspace, step=step, ecc_module=ecc_module)

    if ecc_module is None:
        workspace.logger.error(
            "defview failed to load design inputs; a readable DEF input is required"
        )
        return False

    ecc_module.def_save(def_path=step.output.def_ or "")

    return save_eccdb_snapshot(workspace, step, ecc_module)
