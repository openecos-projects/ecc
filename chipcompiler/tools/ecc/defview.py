"""Defview step: read the PDK LEFs plus the design DEF and export geometry.

The step performs no physical-design operation; it exists so a DEF-only
workspace can be opened in Chip Viewer through the regular flow machinery
(the engine resolves the first step's DEF input from the workspace origin).
"""

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.runner import get_eda_instance


def run_defview(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    """Load LEF+DEF inputs and write the step's geometry snapshot."""
    from .execution.view import run_defview as run

    return run(workspace, step, ecc_module, get_eda_instance=get_eda_instance)
