"""Select pre/post-CTS inputs and supply the actual design's IO-cell context."""

from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.sdc import is_generated_sdc

from .execution.constraints import _reads_clock_tree as _reads_clock_tree
from .execution.constraints import prepare_loaded_context
from .execution.constraints import reads_clock_tree as reads_clock_tree
from .execution.constraints import step_tcl_path as step_tcl_path
from .module import ECCToolsModule


def prepare_timing_context(
    workspace: Workspace, step: WorkspaceStep, ecc_module: ECCToolsModule | None = None
) -> None:
    """Resolve the generated IO rules from fresh EccDB data before timing runs."""
    if workspace.pdk.sdc is None or not is_generated_sdc(workspace.pdk.sdc):
        return
    owns_module = ecc_module is None
    if ecc_module is None:
        from .runner import create_db_engine

        ecc_module = create_db_engine(workspace, step)
    if ecc_module is None:
        raise RuntimeError(f"Cannot load {step.name}'s input to classify timing IO cells")
    try:
        prepare_loaded_context(workspace, step, ecc_module)
    finally:
        if owns_module:
            ecc_module.close()
