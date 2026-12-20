"""Manifest runtime-process lifecycle for one locked ECC run."""

import os
import signal
import sys
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.project.runtime_processes import (
    RuntimeProcessError,
    build_runtime_entry,
    create_run_log,
    normalize_log_path,
    normalize_run_id,
    normalize_runtime_id,
    register_runtime_process,
    require_unused_run_id,
    unregister_runtime_process,
    write_run_result,
)


@dataclass
class RunOutcome:
    run_id: str | None = None
    succeeded: bool = False
    error: dict[str, str] | None = None

    def record_execution(self, *, succeeded: bool, failed_step_error: str | None = None) -> None:
        self.succeeded = succeeded
        if failed_step_error is not None:
            self.error = {"code": "step_worker_failed", "message": failed_step_error}


@contextmanager
def locked_run_session(command_input, workspace_path):
    """Hold the Workspace lock across run-ID validation, optional log capture, and execution.

    When ``--run-id`` or ``--log-file`` is supplied on an existing Workspace,
    this context keeps the Workspace lock held from ``require_unused_run_id``
    through execution so another process cannot claim the same ID in between.
    An explicit ``--log-file`` captures stdout/stderr before preflight
    (§13.1 step 2); otherwise ``managed_run_process`` opens the default log.
    """
    if not (command_input.run_id or command_input.log_file):
        yield None
        return
    run_id = normalize_run_id(command_input.run_id)
    log_path = normalize_log_path(command_input.log_file, run_id)
    path = Path(workspace_path)
    if not path.is_dir():
        yield None
        return
    from chipcompiler.utility.workspace_lock import workspace_lock

    with workspace_lock(path, blocking=not command_input.no_wait):
        require_unused_run_id(path, run_id)
        if not command_input.log_file:
            yield None
            return
        with _open_run_log_stdio(path, log_path) as log_descriptor:
            yield log_descriptor


@contextmanager
def _open_run_log_stdio(workspace_path: Path, log_path: str):
    log_descriptor = create_run_log(workspace_path, log_path)
    try:
        with _redirect_stdio_to_descriptor(log_descriptor, enabled=True):
            yield log_descriptor
    finally:
        os.close(log_descriptor)


@contextmanager
def managed_run_process(
    command_input, project_dir, workspace_id, workspace, *, workspace_path: str, run_log=None
):
    """Register the run and persist its terminal result before unregistering."""
    from chipcompiler import __version__

    run_id = normalize_run_id(command_input.run_id)
    runtime_id = normalize_runtime_id(
        command_input.runtime_id,
        default=f"external:{__version__}",
    )
    log_path = normalize_log_path(command_input.log_file, run_id)
    if run_log is None:
        require_unused_run_id(workspace_path, run_id)
        log_descriptor = create_run_log(workspace_path, log_path)
        close_log = True
    else:
        # Explicit --log-file: locked_run_session already opened the log and
        # redirected stdio before preflight; this context only registers.
        log_descriptor = run_log
        close_log = False
    cancel_event = threading.Event()
    outcome = RunOutcome(run_id=run_id)
    interrupted = False
    returned = False
    result_write_error = None
    old_handler = None
    registered_entry = None
    old_run_id = getattr(workspace, "_ecc_run_id", None)
    old_cancel_event = getattr(workspace, "_ecc_cancel_event", None)
    try:
        _ensure_process_group_leader()
        old_handler = signal.getsignal(signal.SIGUSR1)
        signal.signal(signal.SIGUSR1, lambda _signum, _frame: cancel_event.set())
        entry = build_runtime_entry(
            project_dir,
            workspace_path,
            run_id=run_id,
            runtime_id=runtime_id,
            log_path=log_path,
        )
        scope = {
            key: value
            for key, value in (
                ("only", command_input.only),
                ("from_step", command_input.from_step),
                ("through_step", command_input.to_step),
            )
            if value is not None
        }
        entry["selection"] = scope

        def recover_stale(reaped_run_id: str) -> None:
            if (Path(workspace_path) / "home" / "flow.json").is_file():
                from chipcompiler.storage.ledger.recovery import recover_interrupted_run

                recover_interrupted_run(
                    Path(workspace_path), run_id=reaped_run_id, allow_markerless=False
                )

        # Only Workspace contention is nonblocking; Project registration writes must serialize.
        register_runtime_process(project_dir, workspace_id, entry, before_replace=recover_stale)
        registered_entry = entry
        workspace._ecc_run_id = run_id
        workspace._ecc_cancel_event = cancel_event
        os.write(log_descriptor, f"ECC run {run_id} started\n".encode())
        # The existing-run paths redirect from locked_run_session before preflight;
        # the fresh-run path (workspace created above this context) redirects
        # here, only when --log-file is explicit.
        with _redirect_stdio_to_descriptor(
            log_descriptor, enabled=run_log is None and bool(command_input.log_file)
        ):
            try:
                yield outcome
                returned = True
            except KeyboardInterrupt:
                interrupted = True
                raise
            except Exception as exc:
                outcome.error = {"code": "flow_failed", "message": str(exc)}
                raise
    finally:
        if registered_entry is not None:
            try:
                state = "succeeded" if outcome.succeeded else "failed"
                if cancel_event.is_set():
                    state = "cancelled"
                elif interrupted:
                    state = "interrupted"
                write_run_result(
                    workspace_path, workspace_id, registered_entry, state, outcome.error
                )
            except OSError as exc:
                result_write_error = exc
                with suppress(OSError):
                    os.write(
                        log_descriptor, f"WARNING: failed to save run result: {exc}\n".encode()
                    )
            with suppress(OSError):
                os.write(log_descriptor, f"ECC run {run_id} finished\n".encode())
                os.fsync(log_descriptor)
            try:
                unregister_runtime_process(project_dir, workspace_id, run_id)
            except Exception as exc:  # Final flow state remains authoritative.
                with suppress(OSError):
                    os.write(
                        log_descriptor,
                        f"WARNING: failed to unregister runtime process: {exc}\n".encode(),
                    )
                    os.fsync(log_descriptor)
        if old_run_id is None:
            workspace.__dict__.pop("_ecc_run_id", None)
        else:
            workspace._ecc_run_id = old_run_id
        if old_cancel_event is None:
            workspace.__dict__.pop("_ecc_cancel_event", None)
        else:
            workspace._ecc_cancel_event = old_cancel_event
        if old_handler is not None:
            signal.signal(signal.SIGUSR1, old_handler)
        if close_log:
            os.close(log_descriptor)
        if returned and outcome.succeeded and result_write_error is not None:
            raise RuntimeProcessError(
                "run_result_write_failed",
                f"Run {run_id} finished, but ECC could not save its result: {result_write_error}",
            ) from result_write_error


@contextmanager
def _redirect_stdio_to_descriptor(descriptor: int, *, enabled: bool):
    """Capture a detached GUI run without leaving a pipe owned by Electron."""
    if not enabled:
        yield
        return
    from chipcompiler.utility.log import flush_cstdio

    saved_fds = (os.dup(1), os.dup(2))
    saved_streams = (sys.stdout, sys.stderr)
    try:
        for stream in saved_streams:
            with suppress(Exception):
                stream.flush()
        flush_cstdio()
        os.dup2(descriptor, 1)
        os.dup2(descriptor, 2)
        sys.stdout = os.fdopen(1, "w", encoding="utf-8", buffering=1, closefd=False)
        sys.stderr = os.fdopen(2, "w", encoding="utf-8", buffering=1, closefd=False)
        yield
    finally:
        for stream in (sys.stdout, sys.stderr):
            with suppress(Exception):
                stream.flush()
        flush_cstdio()
        os.dup2(saved_fds[0], 1)
        os.dup2(saved_fds[1], 2)
        os.close(saved_fds[0])
        os.close(saved_fds[1])
        sys.stdout, sys.stderr = saved_streams


def run_identity_error(command_input, *, workspace_id: str, workspace: str):
    """Reject a malformed ``--run-id``, ``--runtime-id`` or ``--log-file``.

    ``managed_run_process`` validates these values too, but a fresh run enters
    it only after the workspace has been created and registered. The run
    dispatcher therefore asks here first, before it touches the project.
    Returns the error result, or ``None`` when the values are acceptable.
    """
    try:
        run_id = normalize_run_id(command_input.run_id)
        normalize_runtime_id(command_input.runtime_id, default="external")
        normalize_log_path(command_input.log_file, run_id)
    except RuntimeProcessError as exc:
        return runtime_process_error_result(exc, workspace_id=workspace_id, workspace=workspace)
    return None


def runtime_process_error_result(exc: RuntimeProcessError, *, workspace_id: str, workspace: str):
    from chipcompiler.cli.core.records import error_record
    from chipcompiler.cli.core.types import CommandResult

    code = 20 if exc.code in {"workspace_running"} else 1
    return CommandResult.err(
        [
            error_record(
                exc.code,
                workspace_id=workspace_id,
                workspace=workspace,
                reason=str(exc),
            )
        ],
        exit_code=code,
    )


def _ensure_process_group_leader() -> None:
    pid = os.getpid()
    if os.getpgid(pid) != pid:
        try:
            os.setpgid(0, 0)
        except OSError as exc:
            raise RuntimeProcessError(
                "invalid_process_group", "ECC run must own an independent process group"
            ) from exc
    if os.getpgid(pid) != pid:
        raise RuntimeProcessError(
            "invalid_process_group", "ECC run must own an independent process group"
        )
