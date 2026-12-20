#!/usr/bin/env python
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep


class EngineDB:
    """
    this class is for ECC lifecycle management
    db : use ecc-tools-idb as the database engine
    """

    from chipcompiler.tools.ecc import ECCToolsModule

    def __init__(self, workspace: Workspace, ecc_module: "ECCToolsModule | None" = None):
        self.workspace = workspace
        self.ecc_module = ecc_module
        self.initialization_error: Exception | None = None

    def has_init(self) -> bool:
        return self.ecc_module is not None and self.ecc_module.ecc is not None

    @property
    def engine(self):
        return self.ecc_module

    def close(self) -> None:
        self.initialization_error = None
        if self.ecc_module is None:
            return

        ecc_module = self.ecc_module
        self.ecc_module = None
        ecc_module.close()

    def create_db_engine(self, step: WorkspaceStep) -> bool:
        """
        create db engine from ecc module
        """
        if self.ecc_module is not None:
            return True

        if step is None:
            return False

        # Synthesis has no physical design input, so the native DB is not
        # applicable until a later flow step provides one.
        if step.name == StepEnum.SYNTHESIS.value:
            return False

        # check eda tool exist
        from chipcompiler.tools import load_tool

        eda_module = load_tool("ecc")
        if eda_module is None:
            return False

        from chipcompiler.runtime.protocol.termination import is_in_step_worker

        if is_in_step_worker():
            # The wrapper constructor imports this same singleton. Protect all
            # initialization, including init_config, before handing it to iDB.
            from importlib import import_module

            from chipcompiler.tools.ecc.native_guard import install_native_crash_guard

            install_native_crash_guard(import_module("ecc_tools_bin.ecc_py"), tool_id="ecc")

        from chipcompiler.tools.ecc import create_db_engine
        from chipcompiler.tools.ecc.runner import EccDesignReadError

        self.initialization_error = None
        try:
            self.ecc_module = create_db_engine(self.workspace, step)
        except EccDesignReadError as error:
            self.initialization_error = error
            self.workspace.logger.error(
                f"ecc db initialization failed for step {step.name}: {error}"
            )
            return False
        if self.ecc_module is not None:
            self.workspace.logger.info(f"ecc db initialize success for step {step.name}.")
            return True
        self.workspace.logger.warning(f"ecc db initialize failed for step {step.name}.")
        return False

    def update_db_from_step(self, step: WorkspaceStep):
        """
        update data after step finished,
        update data by read the def or verilog, parsing nessary infomation,
        for example,
        if step is "placement", read instances from the step output def and update the db engine.
        """
        _ = step.output.def_
        if self.ecc_module is None:
            raise RuntimeError("ECC database is not initialized")
        self.ecc_module.read_def()
