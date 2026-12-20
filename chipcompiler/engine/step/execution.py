import logging

from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.engine.db import EngineDB
from chipcompiler.engine.step.launch import _prepare_log_file as _prepare_log_file
from chipcompiler.engine.step.launch import execute_step_subprocess
from chipcompiler.engine.step.launch import logger as logger
from chipcompiler.runtime.protocol.worker import STEP_WORKER_MODULE, StepExecutionResult
from chipcompiler.utility.log import Logger, flush_cstdio


def _execute_in_worker(
    workspace: Workspace,
    workspace_step: WorkspaceStep,
    engine_db: EngineDB | None,
    *,
    observer=None,
    started_at: float | None = None,
    worker_module: str = STEP_WORKER_MODULE,
    layout_image: bool = True,
    replay_attempt: str | None = None,
) -> StepExecutionResult:
    return execute_step_subprocess(
        workspace,
        workspace_step,
        observer=observer,
        started_at=started_at,
        worker_module=worker_module,
        layout_image=layout_image,
        replay_attempt=replay_attempt,
    )


def execute_tool_step(
    workspace: Workspace,
    workspace_step: WorkspaceStep,
    engine_db: EngineDB | None,
    *,
    observer=None,
    started_at: float | None = None,
    worker_module: str = STEP_WORKER_MODULE,
    layout_image: bool = True,
    replay_attempt: str | None = None,
) -> StepExecutionResult:
    kwargs = {
        "observer": observer,
        "started_at": started_at,
        "worker_module": worker_module,
        "layout_image": layout_image,
    }
    if replay_attempt is not None:
        kwargs["replay_attempt"] = replay_attempt
    return _execute_in_worker(workspace, workspace_step, engine_db, **kwargs)


def record_tool_failure(
    tool_logger: logging.Logger | Logger,
    step_tag: str,
    error: BaseException,
) -> str:
    flush_cstdio()
    message = _tool_error_message(step_tag, error)
    tool_logger.error(f"[STEP] {step_tag} failed: {message}")
    tool_logger.exception(f"[STEP] {step_tag} exception details")
    return message


def _tool_error_message(step_tag: str, error: BaseException) -> str:
    if isinstance(error, SystemExit):
        return f"{step_tag} exited unexpectedly (code {error.code!r})."
    return str(error) or type(error).__name__
