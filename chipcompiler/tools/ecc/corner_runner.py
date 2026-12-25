"""Cancellable, memory-throttled STA, power and Harden workers with Liberty affinity."""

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
from multiprocessing.connection import _ConnectionBase, wait
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Generic, Protocol, TypeVar

from chipcompiler.data import workspace_config_key_path
from chipcompiler.engine.memory import get_process_rss_mb, read_memory_status
from chipcompiler.engine.worker import arm_parent_death_signal
from chipcompiler.tools.ecc.design_input import DesignInputSpec, load_design_into_module
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.utility.log import capture_stdio_to_file
from chipcompiler.utility.threads import env_thread_budget, thread_budget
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


T = TypeVar("T", bound=CornerTask)
R = TypeVar("R")
# Destroying large native databases (iDB + SPEF + Liberty) on process exit can
# take well over 5 seconds on ~100k+ instance designs.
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
    value = config.get("max_parallel_corners", 1)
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
def isolated_corner_module(
    design_input: DesignInputSpec, work_dir: Path, feature_dir: Path
) -> Iterator[ECCToolsModule]:
    module = ECCToolsModule()
    try:
        if not load_design_into_module(
            module, design_input, work_dir=work_dir, feature_dir=feature_dir
        ):
            raise RuntimeError("Corner worker requires a DEF or Verilog design input")
        yield module
    finally:
        module.close()


def _corner_pool_worker(
    design_input: DesignInputSpec,
    handler: Callable[[ECCToolsModule, T], R],
    first_job: T,
    conn: _ConnectionBase,
) -> None:
    if sys.platform == "linux":
        arm_parent_death_signal()
    from chipcompiler.replay.capture import anchor_native_capture

    with conn, ExitStack() as lifetime:
        module = None
        job = first_job
        while job is not None:
            with capture_stdio_to_file(job.log_path):
                try:
                    anchor_native_capture()
                    if module is None:
                        module = lifetime.enter_context(
                            isolated_corner_module(design_input, job.work_dir, job.feature_dir)
                        )
                    else:
                        module.update_step_paths(
                            output_dir=job.work_dir, feature_dir=job.feature_dir
                        )
                    result = handler(module, job)
                except BaseException:
                    traceback.print_exc()
                    sys.stderr.flush()
                    raise
            # The coordinator may publish immediately: flush both Python and C first.
            conn.send(("done", result))
            try:
                job = conn.recv()
            except EOFError:
                return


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
    started_at: float = field(default_factory=time.monotonic)
    last_line: str = ""
    state: _State = _State.BUSY
    deadline: float = 0.0

    def rss_mb(self) -> float:
        pid = self.process.pid
        assert pid is not None  # Only started processes enter the pool.
        return get_process_rss_mb(pid)

    def failure(self, reason: str) -> RuntimeError:
        return RuntimeError(f"Corner worker {reason} ({self.job.label}); log: {self.job.log_path}")

    def receive(self):
        # The sentinel can win the race with the connection. Never block on a
        # dead worker, but consume a buffered result before considering its exit.
        if not self.conn.poll():
            raise self.failure(f"exited with {self.process.exitcode} without result")
        try:
            kind, result = self.conn.recv()
        except (EOFError, OSError) as exc:
            # EOF can precede the process sentinel by a few milliseconds.
            self.process.join(timeout=0.2)
            code = self.process.exitcode
            reason = "pipe EOF" if code is None else f"exited with {code} without result"
            raise self.failure(reason) from exc
        if kind != "done":
            raise self.failure("sent an invalid response")
        return result

    def dispatch(self, task: tuple[int, T] | None) -> None:
        try:
            self.conn.send(None if task is None else task[1])
        except (EOFError, OSError) as exc:
            raise self.failure("broken pipe") from exc
        if task is None:
            self.state = _State.SHUTTING_DOWN
            self.deadline = time.monotonic() + _SHUTDOWN_TIMEOUT
        else:
            self.index, self.job = task
            self.started_at = time.monotonic()
            self.last_line = ""

    def shutdown_complete(self) -> bool:
        code = self.process.exitcode
        if code is not None:
            if code != 0:
                raise self.failure(f"exited with {code} during shutdown")
            self.process.join()
            self.process.close()
            self.conn.close()
            return True
        if time.monotonic() >= self.deadline:
            raise self.failure("shutdown timeout")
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


def run_corner_pool(
    design_input: DesignInputSpec,
    handler: Callable[[ECCToolsModule, T], R],
    jobs: Sequence[T],
    workers: int,
    check: Callable[[], None],
    *,
    heartbeat_interval: float = 25.0,
) -> list[R]:
    """Run a fixed plan in spawned workers, returning results in plan order."""
    context = multiprocessing.get_context("spawn")
    active: list[_Worker[T]] = []
    pending = list(enumerate(jobs))
    results: dict[int, R] = {}
    total = len(jobs)
    last_progress = None
    estimated_memory = max(1024, get_process_rss_mb(os.getpid()) * 2)

    def busy() -> list[_Worker[T]]:
        return [w for w in active if w.state is _State.BUSY]

    def take(preferred: tuple[str, ...] | None = None) -> tuple[int, T]:
        index, job = _pop_next_job(
            pending,
            preferred_liberty=preferred,
            active_liberties={w.job.liberty_key for w in busy()},
        )
        job.log_path.unlink(missing_ok=True)
        return index, job

    try:
        while active or pending:
            check()
            rss = [w.rss_mb() for w in active]
            if rss:
                estimated_memory = max(estimated_memory, max(rss) * 1.5)
            while pending and len(active) < max(1, workers):
                reserved = sum(max(0, estimated_memory - used) for used in rss)
                if active and memory_headroom_mb() < estimated_memory + reserved:
                    break
                index, job = take()
                parent, child = context.Pipe()
                process = context.Process(
                    target=_corner_pool_worker, args=(design_input, handler, job, child)
                )
                try:
                    process.start()
                except BaseException:
                    parent.close()
                    process.close()
                    raise
                finally:
                    child.close()
                active.append(_Worker(process, parent, index, job))
                rss.append(active[-1].rss_mb())

            if last_progress is None:
                emit_corner_progress(0, total, active=[w.job.label for w in busy()])
                last_progress = time.monotonic()
            ready = wait(
                [w.conn for w in busy()] + [w.process.sentinel for w in active],
                timeout=0.05,
            )
            for worker in active[:]:
                if worker.state is _State.SHUTTING_DOWN:
                    if worker.shutdown_complete():
                        active.remove(worker)
                    continue
                if worker.conn in ready or worker.process.sentinel in ready:
                    results[worker.index] = worker.receive()
                    check()
                    latest = worker.job.label
                    last_progress = time.monotonic()
                    elapsed = last_progress - worker.started_at
                    worker.dispatch(take(worker.job.liberty_key) if pending else None)
                    emit_corner_progress(
                        len(results),
                        total,
                        latest=latest,
                        elapsed_s=elapsed,
                        active=[w.job.label for w in busy()],
                    )
            now = time.monotonic()
            if now - last_progress >= heartbeat_interval and (running := busy()):
                _heartbeat(len(results), total, running, now)
                last_progress = now
        check()
        return [results[i] for i in range(len(jobs))]
    finally:
        for worker in active:
            worker.conn.close()
            if worker.process.is_alive():
                worker.process.terminate()
        for worker in active:
            process = worker.process
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
