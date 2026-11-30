#!/usr/bin/env python
from chipcompiler.data import StepEnum, Workspace, WorkspaceStep
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule


class EngineDB:
    """
    this class is for ECC lifecycle management
    Manages the active EccDB or iDB tool module.
    """

    def __init__(self, workspace: Workspace, ecc_module: EccModule | None = None):
        self.workspace = workspace
        self.ecc_module = ecc_module
        self.initialization_error: Exception | None = None

    def has_init(self) -> bool:
        if isinstance(self.ecc_module, EccDbModule):
            return self.ecc_module.eccdb_database is not None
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
        if self.ecc_module is None:
            raise RuntimeError("ECC database is not initialized")
        if isinstance(self.ecc_module, EccDbModule):
            if step.output.db is not None and self.ecc_module.is_db_data_exists(step.output.db):
                self.ecc_module.load_data(step.output.db)
            elif step.output.def_ is not None:
                self.ecc_module.read_def(step.output.def_)
        else:
            self.ecc_module.read_def()
