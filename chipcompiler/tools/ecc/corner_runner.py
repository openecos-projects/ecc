"""Cancellable, memory-throttled native corner workers with Liberty affinity."""

import json
import multiprocessing
import os
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from enum import Enum, auto
from multiprocessing.connection import Connection, _ConnectionBase, wait
from multiprocessing.process import BaseProcess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Generic, Protocol, TypeVar

from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.runtime.supervisor.memory import get_process_rss_mb, read_memory_status
from chipcompiler.runtime.worker.signals import arm_parent_death_signal
from chipcompiler.tools.ecc.corner_supervisor import (
    Corner,
    Invocation,
    bind_invocation_env,
    cancel_corners,
    complete_reused_corner,
    fail_invalid_completion,
    finish_corner,
    make_invocation,
    open_crash_pipe,
    publish_completion,
    validate_completion,
)
from chipcompiler.tools.ecc.design_input import DesignInputSpec, load_design_into_module
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.native_guard import install_native_crash_guard
from chipcompiler.utility.log import capture_stdio_to_file
from chipcompiler.utility.threads import ENV_THREADS, env_thread_budget, thread_budget
from chipcompiler.utility.tool_log import read_log_tail_since


class CornerTask(Protocol):
    @property
    def work_dir(self) -> Path: ...

    @property
    def feature_dir(self) -> Path: ...

    @property
    def log_path(self) -> Path: ...

    @property
    def liberty_key(self) -> tuple[str, ...]: ...

    @property
    def label(self) -> str: ...

    @property
    def supervision(self) -> Corner: ...


T = TypeVar("T", bound=CornerTask)
R = TypeVar("R")
# Destroying large EccDB, SPEF and Liberty databases can take well over five seconds.
_SHUTDOWN_TIMEOUT = 60.0


def workspace_sta_config_path(workspace) -> str | None:
    """Prefer the workspace's own STA file over a stale shared config path."""
    directory = getattr(workspace, "directory", None)
    if directory is not None:
        local = workspace_config_key_path(directory, "sta")
        if local is not None and local.is_file():
            return os.fspath(local)
    path = workspace.config.get("sta")
    return os.fspath(path) if path else None


def _sta_config(workspace) -> dict:
    path = workspace_sta_config_path(workspace)
    if path is None:
        return {}
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def sta_output_sdf(workspace) -> bool:
    """Legacy workspaces generated SDF for every timing corner."""
    try:
        config = _sta_config(workspace)
    except FileNotFoundError:
        return True
    value = config.get("output_sdf", True)
    if not isinstance(value, bool):
        raise ValueError("STA output_sdf must be a boolean")
    return value


def corner_workers(workspace) -> int:
    """Bound concurrent corner workers by STA config, signoff count, and CPU budget."""
    config = _sta_config(workspace)
    value = config.get("max_parallel_corners", 5)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("STA max_parallel_corners must be a positive integer")
    corner_count = sum(
        len(corners) for group in config.get("signoff", []) for corners in group.values()
    )
    if sys.platform != "linux":
        return 1
    env_budget = env_thread_budget()
    if env_budget is not None:
        return min(value, max(1, corner_count), env_budget)
    cpu_count = min(max(1, os.cpu_count() or 1), thread_budget())
    return min(value, max(1, corner_count), cpu_count)


def memory_headroom_mb():
    status = read_memory_status()
    return max(0, status.available_mb - max(1024, status.total_mb * 0.1))


def _liberty_memory_mb(jobs: Sequence[CornerTask]) -> float:
    """Estimate per-worker RSS before the largest corner's Liberty files are parsed."""
    largest_bytes = 0
    for job in jobs:
        corner_bytes = 0
        for path in dict.fromkeys(job.liberty_key):
            with suppress(OSError):
                corner_bytes += os.path.getsize(path)
        largest_bytes = max(largest_bytes, corner_bytes)
    # Allow 18x the raw text for LibertyCache, native timing/power tables and headroom.
    return largest_bytes / 1024**2 * 18.0


def get_process_tree_rss_mb(pid: int) -> float:
    pending = [pid]
    seen = set()
    rss = 0.0
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        rss += get_process_rss_mb(current)
        for path in Path(f"/proc/{current}/task").glob("*/children"):
            with suppress(OSError, ValueError):
                pending.extend(int(value) for value in path.read_text().split())
    return rss


def check_cancelled(workspace):
    observer = getattr(workspace, "_runtime_flow_observer", None)
    callback = getattr(observer, "raise_if_cancelled", None)
    if callable(callback):
        callback()
    event = getattr(workspace, "_ecc_cancel_event", None)
    if event is not None and event.is_set():
        raise RuntimeError("Corner run cancelled")


@contextmanager
def isolated_corner_module(
    design_input: DesignInputSpec,
    work_dir: Path,
    feature_dir: Path,
    *,
    lifetime: ExitStack | None = None,
) -> Iterator[ECCToolsModule]:
    module = ECCToolsModule()
    install_native_crash_guard(module, tool_id="ecc")
    with ExitStack() as local:
        # __enter__ can fail before yield. The worker must notify its parent before
        # even a partially initialized DB starts potentially blocking teardown.
        (lifetime if lifetime is not None else local).callback(module.close)
        if not load_design_into_module(
            module, design_input, work_dir=work_dir, feature_dir=feature_dir
        ):
            raise RuntimeError(
                "Corner worker requires a Binary v3 bundle, DEF or Verilog design input"
            )
        yield module


def emit_corner_progress(
    completed: int,
    total: int,
    *,
    latest: str | None = None,
    elapsed_s: float | None = None,
    active: Sequence[str] = (),
    detail: str = "",
) -> None:
    """Publish one flushed line to the parent step log."""
    parts = []
    if latest:
        duration = f" {elapsed_s:.1f}s" if elapsed_s is not None else ""
        parts.append(f"latest: {latest}{duration}")
    if active:
        parts.append(f"active: {', '.join(active)}")
    if detail:
        parts.append(detail)
    suffix = f" ({'; '.join(parts)})" if parts else ""
    print(f"[progress] corners {completed}/{total} completed{suffix}", flush=True)


def serial_corners(jobs: Sequence[T], check: Callable[[], None]) -> Iterator[T]:
    """Report a completion only when the caller advances past a successful job."""
    total = len(jobs)
    for completed, job in enumerate(jobs):
        check()
        emit_corner_progress(completed, total, active=[job.label])
        started = time.monotonic()
        yield job
        emit_corner_progress(
            completed + 1, total, latest=job.label, elapsed_s=time.monotonic() - started
        )
    check()


@contextmanager
def _job_log(path: Path) -> Iterator[None]:
    from chipcompiler.replay.capture import anchor_native_capture

    with capture_stdio_to_file(path):
        try:
            anchor_native_capture()
            yield
        except BaseException:
            traceback.print_exc()
            sys.stderr.flush()
            raise


def _corner_pool_worker(
    design_input: DesignInputSpec,
    handler: Callable[[ECCToolsModule, T], R],
    first_job: T,
    first_invocation: Invocation,
    conn: _ConnectionBase,
    crash_pipe: Connection | None,
    threads: int | None = None,
) -> None:
    if threads is not None:
        os.environ[ENV_THREADS] = str(threads)
    if sys.platform == "linux":
        arm_parent_death_signal()
    with conn:
        with ExitStack() as lifetime:
            if crash_pipe is not None:
                lifetime.enter_context(crash_pipe)
                os.environ["ECOS_CRASH_PIPE_FD"] = str(crash_pipe.fileno())
            module = None
            job, invocation = first_job, first_invocation
            try:
                while True:
                    bind_invocation_env(invocation)
                    with _job_log(job.log_path):
                        if module is None:
                            scope = isolated_corner_module(
                                design_input, job.work_dir, job.feature_dir, lifetime=lifetime
                            )
                            module = lifetime.enter_context(scope)
                        else:
                            module.update_step_paths(
                                output_dir=job.work_dir, feature_dir=job.feature_dir
                            )
                        result = handler(module, job)
                    publish_completion(invocation)
                    conn.send(("done", result))
                    try:
                        message = conn.recv()
                    except EOFError:
                        return
                    if message is None:
                        break
                    job, invocation = message
            except BaseException:
                with suppress(OSError):
                    conn.send(("failed", None))
                with suppress(OSError):
                    conn.close()
                raise
        # Only a shutdown request followed by normal native teardown reaches here.
        with suppress(OSError):
            conn.send(("closed", None))


def _pop_next_job(
    pending: list[tuple[int, T]],
    *,
    preferred_liberty: tuple[str, ...] | None,
    active_liberties: set[tuple[str, ...]],
) -> tuple[int, T]:
    """Reuse a warm library, otherwise claim the largest free group, then steal."""
    counts = Counter(job.liberty_key for _, job in pending)
    key = max(counts, key=lambda k: (k == preferred_liberty, k not in active_liberties, counts[k]))
    return pending.pop(next(i for i, (_, job) in enumerate(pending) if job.liberty_key == key))


class _State(Enum):
    BUSY = auto()
    SHUTTING_DOWN = auto()


@dataclass
class _Worker(Generic[T]):
    process: BaseProcess
    conn: _ConnectionBase
    index: int
    job: T
    invocation: Invocation
    started_at: float = field(default_factory=time.monotonic)
    last_line: str = ""
    state: _State = _State.BUSY
    deadline: float = 0.0
    closed_ack: bool = False
    conn_open: bool = True

    def rss_mb(self) -> float:
        pid = self.process.pid
        assert pid is not None  # Only started processes enter the pool.
        return get_process_rss_mb(pid)

    def close_conn(self) -> None:
        if self.conn_open:
            self.conn.close()
            self.conn_open = False

    def receive(self):
        try:
            if not self.conn_open or not self.conn.poll():
                return None
            message = self.conn.recv()
            if isinstance(message, tuple) and len(message) == 2:
                return message
        except (EOFError, OSError):
            pass
        self.close_conn()
        return None

    def drain_shutdown(self) -> None:
        message = self.receive()
        if message is not None:
            self.closed_ack = message == ("closed", None)
            self.close_conn()

    def cleanup_completed(self) -> bool:
        if self.state is _State.SHUTTING_DOWN:
            self.drain_shutdown()
            return self.closed_ack
        return False


def _heartbeat(completed: int, total: int, active: Sequence[_Worker[T]], now: float) -> None:
    for worker in active:
        lines, _ = read_log_tail_since(worker.job.log_path, None)
        if lines and lines[-1] != worker.last_line:
            worker.last_line = lines[-1]
            emit_corner_progress(
                completed, total, active=[worker.job.label], detail=lines[-1][:120]
            )
            return
    elapsed = [f"{w.job.label} {now - w.started_at:.0f}s" for w in active]
    emit_corner_progress(completed, total, active=elapsed)


def _reap_process(process: BaseProcess, *, grace: float = 5.0) -> None:
    process.join(timeout=grace)
    if process.is_alive():
        process.terminate()
        process.join(timeout=5.0)
    if process.is_alive():
        process.kill()
        process.join()


def _spawn(
    context, design_input, handler, threads: int | None, index: int, job: T, invocation: Invocation
) -> _Worker[T]:
    with ExitStack() as local:
        crash_pipe = open_crash_pipe()
        if crash_pipe is not None:
            local.enter_context(crash_pipe)
        parent, child = context.Pipe()
        local.callback(child.close)
        process = context.Process(
            target=_corner_pool_worker,
            args=(design_input, handler, job, invocation, child, crash_pipe, threads),
        )
        try:
            process.start()
        except BaseException:
            parent.close()
            process.close()
            raise
    return _Worker(process, parent, index, job, invocation)


def run_corner_pool(
    design_input: DesignInputSpec,
    handler: Callable[[ECCToolsModule, T], R],
    jobs: Sequence[T],
    workers: int,
    check: Callable[[], None],
    *,
    initial_memory_mb: float = 0.0,
    heartbeat_interval: float = 25.0,
) -> list[R]:
    """Run a fixed plan in spawned workers, returning results in plan order."""
    context = multiprocessing.get_context("spawn")
    active: list[_Worker[T]] = []
    pending = list(enumerate(jobs))
    results: dict[int, R] = {}
    total = len(jobs)
    last_progress = None
    liberty_mb = _liberty_memory_mb(jobs)
    estimated_memory = max(
        1024.0,
        initial_memory_mb + liberty_mb,
        get_process_rss_mb(os.getpid()) * 2,
    )
    planned_workers = min(max(1, workers), max(1, total))
    if planned_workers > 1:
        headroom = memory_headroom_mb()
        planned_workers = (
            min(planned_workers, max(1, int(headroom // estimated_memory))) if headroom > 0 else 1
        )
    threads = max(1, thread_budget() // planned_workers) if planned_workers > 1 else None

    def busy() -> list[_Worker[T]]:
        return [w for w in active if w.state is _State.BUSY]

    def take(preferred: tuple[str, ...] | None = None) -> tuple[int, T, Invocation]:
        index, job = _pop_next_job(
            pending,
            preferred_liberty=preferred,
            active_liberties={w.job.liberty_key for w in busy()},
        )
        job.log_path.unlink(missing_ok=True)
        return index, job, make_invocation(job.supervision, index, job.log_path, root)

    def _fail_worker(worker: _Worker[T], *, invalid_status: str | None = None) -> None:
        active.remove(worker)
        worker.close_conn()
        if invalid_status is not None:
            _reap_process(worker.process, grace=0)
            fail_invalid_completion(worker.process, worker.invocation, invalid_status)
        _reap_process(worker.process)
        finish_corner(worker.process, worker.invocation, completed=False)

    def shutdown(worker: _Worker[T]) -> None:
        worker.drain_shutdown()
        if worker.process.exitcode is not None:
            # The sentinel can become ready before the pipe.
            worker.drain_shutdown()
            worker.close_conn()
            worker.process.join()
            active.remove(worker)
            finish_corner(worker.process, worker.invocation, completed=worker.closed_ack)
        elif time.monotonic() >= worker.deadline:
            _fail_worker(worker)

    def dispatch(worker: _Worker[T]) -> None:
        task = take(worker.job.liberty_key) if pending else None
        # Until send succeeds, a crash belongs to the current invocation.
        try:
            worker.conn.send(None if task is None else (task[1], task[2]))
        except (EOFError, OSError):
            _fail_worker(worker)
        if task is None:
            worker.state = _State.SHUTTING_DOWN
            worker.deadline = time.monotonic() + _SHUTDOWN_TIMEOUT
            return
        complete_reused_corner(worker.invocation)
        worker.index, worker.job, worker.invocation = task
        worker.started_at = time.monotonic()
        worker.last_line = ""

    def complete(worker: _Worker[T]) -> float:
        match worker.receive():
            case ("done", result):
                status = validate_completion(worker.invocation)
                if status != "ok":
                    _fail_worker(worker, invalid_status=status)
                results[worker.index] = result
            case _:
                _fail_worker(worker)
        check()
        latest, started = worker.job.label, worker.started_at
        dispatch(worker)
        now = time.monotonic()
        emit_corner_progress(
            len(results),
            total,
            latest=latest,
            elapsed_s=now - started,
            active=[w.job.label for w in busy()],
        )
        return now

    with TemporaryDirectory(prefix="ecc-corners-") as directory:
        root = Path(directory)
        try:
            while active or pending:
                check()
                rss = [w.rss_mb() for w in active]
                if rss:
                    estimated_memory = max(estimated_memory, max(rss) * 1.5)
                while pending and len(active) < planned_workers:
                    reserved = sum(max(0, estimated_memory - used) for used in rss)
                    if active and memory_headroom_mb() < estimated_memory + reserved:
                        break
                    active.append(_spawn(context, design_input, handler, threads, *take()))
                    rss.append(active[-1].rss_mb())
                if last_progress is None:
                    emit_corner_progress(0, total, active=[w.job.label for w in busy()])
                    last_progress = time.monotonic()
                ready = []
                if not any(w.process.exitcode is not None for w in active):
                    ready = wait(
                        [w.conn for w in active if w.conn_open]
                        + [w.process.sentinel for w in active],
                        timeout=0.05,
                    )
                for worker in active[:]:
                    if worker.state is _State.SHUTTING_DOWN:
                        shutdown(worker)
                    elif (
                        worker.process.exitcode is not None
                        or worker.conn in ready
                        or worker.process.sentinel in ready
                    ):
                        last_progress = complete(worker)
                now = time.monotonic()
                if now - last_progress >= heartbeat_interval and (running := busy()):
                    _heartbeat(len(results), total, running, now)
                    last_progress = now
            check()
            return [results[i] for i in range(total)]
        finally:
            try:
                # Keep busy workers waiting on recv() until cancellation, not EOF.
                cancel_corners([(w.process, w.invocation, w.cleanup_completed) for w in active])
            finally:
                for worker in active:
                    worker.close_conn()
