"""Publish the physical input of post-route LEC as an independent view artifact.

LEC remains a netlist proof. This export neither changes its verdict nor becomes
a physical flow input; it provides a saved view of the design that was checked.
"""

from dataclasses import replace

from chipcompiler.data import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.artifact_reuse import (
    can_reuse_input_bundle,
    copy_design_file,
    reusable_design_exports,
)
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.runner import EccDesignReadError, create_db_engine
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from chipcompiler.utility.path import require_path


def save_checked_layout(
    workspace: Workspace, step: WorkspaceStep, module: EccDbModule | None = None
) -> bool:
    if not step.input.def_:
        return False
    view = build_step(
        workspace,
        step.name,
        input_def=step.input.def_,
        input_verilog=None,
        input_db=step.input.db,
        tool=step.tool,
        step_directory=step.directory,
    )
    owned = module is None
    try:
        output_def = require_path(view.output.def_, "checked DEF")
        definition = reusable_design_exports(view).def_ if owned else None
        if definition is not None:
            copy_design_file(definition, output_def)
            if save_eccdb_snapshot(workspace, view, None, reuse_inputs=True):
                return True
        if module is None:
            try:
                module = create_db_engine(workspace, view)
            except EccDesignReadError:
                if view.input.db is None:
                    raise
                view = replace(view, input=replace(view.input, db=None))
                module = create_db_engine(workspace, view)
        if module is None:
            raise ValueError("Cannot load the checked physical input")
        if definition is None and module.def_save(def_path=output_def) is False:
            raise ValueError("Checked DEF was not published")
        reuse_inputs = owned and can_reuse_input_bundle(view, module)
        if not save_eccdb_snapshot(workspace, view, module, reuse_inputs=reuse_inputs):
            raise ValueError("EccDB snapshot was not published")
        return True
    except Exception as error:
        workspace.logger.warning("Post-route LEC layout unavailable: %s", error)
        return False
    finally:
        if owned and module is not None:
            module.close()
