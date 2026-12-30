"""Isolated, cancellable, memory-throttled native corner workers.

STA and multi-corner power share this lifecycle: each corner runs in a spawned
process that reloads one database snapshot, so the OS reclaims native state.
"""

import json
import multiprocessing
import os
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.runtime.supervisor.memory import get_process_rss_mb, read_memory_status
from chipcompiler.runtime.worker.signals import arm_parent_death_signal
from chipcompiler.tools.ecc.corner_supervisor import cancel_corners, finish_corner, start_corner
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.native_guard import install_native_crash_guard
from chipcompiler.utility.log import redirect_stdio_to_file
from chipcompiler.utility.threads import env_thread_budget, thread_budget
from chipcompiler.utility.tool_log import read_log_tail_since


def corner_workers(workspace) -> int:
    """Bound concurrent corner workers by STA config, signoff count, and CPU budget."""
    path = workspace.config.get("sta")
    if not path:
        return 1
    with open(path, encoding="utf-8") as stream:
        config = json.load(stream)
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
    db_config, snapshot, work_dir, feature_dir, log_path, *, netlist_only=False
) -> Iterator[ECCToolsModule]:
    """Worker-side bootstrap: redirect output, load the snapshot, release on exit."""
    from chipcompiler.replay.capture import anchor_native_capture

    arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    anchor_native_capture()
    module = ECCToolsModule()
    install_native_crash_guard(module, tool_id="ecc")
    try:
        module.init_config(db_config, work_dir, feature_dir)
        if netlist_only:
            from .eccdb_module import database_type

            module.eccdb_database = database_type().open_binary(snapshot, load_mask="netlist_only")
        elif not module.load_data(snapshot):
            raise RuntimeError("Corner worker failed to load candidate database snapshot")
        yield module
    finally:
        module.close()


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


@dataclass
class _ActiveCorner:
    log_path: Path
    label: str
    started_at: float = field(default_factory=time.monotonic)
    last_line: str = ""


def _heartbeat(completed: int, total: int, active: Sequence[_ActiveCorner], now: float) -> None:
    for corner in active:
        lines, _ = read_log_tail_since(corner.log_path, None)
        if lines and lines[-1] != corner.last_line:
            corner.last_line = lines[-1]
            emit_corner_progress(completed, total, active=[corner.label], detail=lines[-1][:120])
            return
    elapsed = [f"{corner.label} {now - corner.started_at:.0f}s" for corner in active]
    emit_corner_progress(completed, total, active=elapsed)


def run_corner_processes(
    target: Callable[..., None],
    jobs: Sequence[tuple],
    workers: int,
    check: Callable[[], None],
    *,
    initial_memory_mb: float = 0.0,
    completed_offset: int = 0,
    total_corners: int | None = None,
    heartbeat_interval: float = 25.0,
) -> None:
    """Run `target(*job)` per job in spawned processes; the last job item is its log path."""
    context = multiprocessing.get_context("spawn")
    active = {}
    pending = deque(enumerate(jobs))
    completed = completed_offset
    total = completed + len(jobs) if total_corners is None else total_corners
    last_progress = None
    estimated_memory = max(1024, initial_memory_mb, get_process_rss_mb(os.getpid()) * 2)
    results = TemporaryDirectory(prefix="ecc-corners-")
    try:
        while active or pending:
            check()
            if active:
                estimated_memory = max(
                    estimated_memory,
                    *(get_process_rss_mb(process.pid) * 1.5 for process in active),
                )
            while pending and len(active) < workers:
                if active:
                    pending_memory = sum(
                        max(0, estimated_memory - get_process_rss_mb(process.pid))
                        for process in active
                    )
                    if memory_headroom_mb() < estimated_memory + pending_memory:
                        break
                index, args = pending.popleft()
                log_path = Path(args[-1])
                job = args[-2] if len(args) > 1 and isinstance(args[-2], dict) else {}
                label = job.get("corner") or job.get("corner_label") or log_path.stem
                log_path.unlink(missing_ok=True)
                process, invocation = start_corner(context, target, args, index, Path(results.name))
                active[process] = (invocation, _ActiveCorner(log_path, label))
            if last_progress is None:
                emit_corner_progress(completed, total, active=[c.label for _, c in active.values()])
                last_progress = time.monotonic()
            for process in list(active):
                if process.exitcode is None:
                    continue
                process.join()
                invocation, corner = active.pop(process)
                finish_corner(process, invocation)
                completed += 1
                last_progress = time.monotonic()
                emit_corner_progress(
                    completed,
                    total,
                    latest=corner.label,
                    elapsed_s=last_progress - corner.started_at,
                    active=[c.label for _, c in active.values()],
                )
            if active:
                now = time.monotonic()
                if now - last_progress >= heartbeat_interval:
                    _heartbeat(completed, total, [c for _, c in active.values()], now)
                    last_progress = now
                time.sleep(0.05)
        check()
    finally:
        cancel_corners([(proc, inv) for proc, (inv, _) in active.items()])
        results.cleanup()
