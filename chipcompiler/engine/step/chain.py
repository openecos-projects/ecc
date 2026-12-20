"""Build workspace steps along the chain the flow policy resolves."""

from typing import Any

from chipcompiler.data.flow.chain import StepChainInputs
from chipcompiler.data.types import LEC_STEP_TOOLS, ToolName
from chipcompiler.tools.chain import (
    apply_info_spef_override,
    build_workspace_step_for_info,
    chain_inputs,
    iter_workspace_steps,
)

__all__ = [
    "StepChainInputs",
    "apply_info_spef_override",
    "build_workspace_step_for_info",
    "chain_inputs",
    "iter_workspace_steps",
    "build_flow_for_workspace",
    "init_db_engine_for_workspace_step",
    "success_state",
    "state_value",
]


def build_flow_for_workspace(workspace, *, create_step_workspaces: bool = True):
    from chipcompiler.engine.flow.runner import EngineFlow

    engine_flow = EngineFlow(workspace=workspace)
    if not engine_flow.has_init():
        raise ValueError("Workspace has no committed Flow")

    if create_step_workspaces:
        engine_flow.create_step_workspaces()
    return engine_flow


def init_db_engine_for_workspace_step(engine_flow, workspace_step):
    if workspace_step.tool in LEC_STEP_TOOLS or workspace_step.tool == ToolName.KLAYOUT:
        return True
    engine_db = getattr(engine_flow, "engine_db", None)
    if engine_db is None:
        from chipcompiler.engine.db import EngineDB

        engine_db = EngineDB(workspace=engine_flow.workspace)
        engine_flow.engine_db = engine_db
    elif engine_db.has_init():
        return True

    return engine_db.create_db_engine(step=workspace_step)


def success_state():
    from chipcompiler.data.types import StateEnum

    return StateEnum.Success


def state_value(state: Any) -> str:
    return getattr(state, "value", str(state))
