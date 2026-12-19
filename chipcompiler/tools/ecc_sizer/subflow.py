from copy import deepcopy
from enum import Enum

from chipcompiler.data import StateEnum, StepEnum
from chipcompiler.data.flow.ledger import invalidate_step_and_suffix, ledger_lock
from chipcompiler.tools.subflow import SubFlow, stage_template


class SizerSubFlowEnum(Enum):
    run_sizer = "run sizer"
    run_preplace = "run preplace"
    run_legalization = "run legalization"
    save_data = "save data"


class SizerSubFlow(SubFlow):
    """Sub-flow of a sizer step.

    Unlike the other tools it rebuilds its stages on every construction, and a
    rebuild invalidates this step and every later one in the flow, so a changed
    stage list never leaves stale results downstream.
    """

    def init_sub_flow(self) -> None:
        from chipcompiler.utility import json_read

        data = json_read(self.workspace_step.subflow.path or "")
        if len(data) > 0:
            self.workspace_step.subflow.steps = data.get("steps", [])
        self.build_sub_flow()

    def stages(self) -> tuple[str, ...]:
        if self.workspace_step.name == StepEnum.PREPLACE.value:
            stages = (SizerSubFlowEnum.run_preplace, SizerSubFlowEnum.save_data)
        else:
            stages = (
                SizerSubFlowEnum.run_sizer,
                SizerSubFlowEnum.run_legalization,
                SizerSubFlowEnum.save_data,
            )
        return tuple(stage.value for stage in stages)

    def _current_stage_names(self) -> list:
        return [step_dict.get("name") for step_dict in self.workspace_step.subflow.steps or []]

    def build_sub_flow(self) -> list[dict]:
        """Rebuild the stage list, resetting the ledger before writing stages.

        The ledger is authoritative, so it is committed first: a failed ledger
        write aborts the rebuild and leaves both the workspace step and
        ``subflow.json`` untouched. Roll back existing ledgers on stage write
        failure. A new workspace has no prior ledger to restore.
        """
        if self._current_stage_names() != list(self.stages()):
            if self.workspace.flow.read_only:
                raise RuntimeError(
                    f"Worker cannot rebuild persisted stages for {self.workspace_step.name}"
                )
            previous_stages = deepcopy(list(self.workspace_step.subflow.steps or []))
            self.workspace_step.subflow.steps = [stage_template(name) for name in self.stages()]
            try:
                invalidated = self._invalidate_owner_and_suffix()
            except Exception:
                self.workspace_step.subflow.steps = previous_stages
                raise
            if not invalidated:
                self.workspace_step.subflow.steps = previous_stages
                raise RuntimeError(
                    f"Failed to persist the flow reset for {self.workspace_step.name}"
                )
            return self.workspace_step.subflow.steps
        self.save()
        return self.workspace_step.subflow.steps

    def _invalidate_owner_and_suffix(self) -> bool:
        """Keep a first-time ledger reset even if the derived stage file cannot be created."""
        flow = self.workspace.flow
        with ledger_lock(flow):
            creating = flow.path is not None and not flow.path.exists()

            def persist_stages() -> bool:
                saved = self.save()
                if not saved and creating:
                    self.workspace.logger.error(
                        "Could not initialize %s stages, retaining the new ledger reset",
                        self.workspace_step.name,
                    )
                    return True
                return saved

            return invalidate_step_and_suffix(
                flow,
                self.workspace_step.name,
                self.workspace_step.tool,
                log=getattr(self.workspace, "logger", None),
                on_locked_commit=persist_stages,
            )

    def reset_stages(self) -> list[dict]:
        if self._current_stage_names() != list(self.stages()):
            self.workspace_step.subflow.steps = [stage_template(name) for name in self.stages()]
        else:
            for step_dict in self.workspace_step.subflow.steps or []:
                step_dict["state"] = StateEnum.Unstart.value
                step_dict["runtime"] = ""
                step_dict["peak memory (mb)"] = 0
                step_dict["info"] = {}
        # Stage reset deliberately touches only subflow.json; the step's own
        # ledger state is reset through the flow API by the caller.
        self.save()
        return self.workspace_step.subflow.steps
