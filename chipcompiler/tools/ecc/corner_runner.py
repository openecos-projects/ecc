"""Isolated, cancellable, memory-throttled native corner workers.

STA and multi-corner power share this lifecycle: each corner runs in a spawned
process that reloads one database snapshot, so the OS reclaims native state.
"""

import json
import multiprocessing
import os
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager

from chipcompiler.engine.memory import get_process_rss_mb, read_memory_status
from chipcompiler.engine.worker import arm_parent_death_signal
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.utility.log import redirect_stdio_to_file
from chipcompiler.utility.threads import env_thread_budget, thread_budget


def corner_workers(workspace) -> int:
    """Bound concurrent corner workers by STA config, signoff count, and CPU budget."""
    path = workspace.config.get("sta")
    if not path:
        return 1
    with open(path, encoding="utf-8") as stream:
        config = json.load(stream)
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
    db_config, snapshot, work_dir, feature_dir, log_path
) -> Iterator[ECCToolsModule]:
    """Worker-side bootstrap: redirect output, load the snapshot, release on exit."""
    from chipcompiler.replay.capture import anchor_native_capture

    arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    anchor_native_capture()
    module = ECCToolsModule()
    try:
        module.init_config(db_config, work_dir, feature_dir)
        if not module.load_data(snapshot):
            raise RuntimeError("Corner worker failed to load candidate database snapshot")
        yield module
    finally:
        module.close()


def run_corner_processes(
    target: Callable[..., None],
    jobs: Sequence[tuple],
    workers: int,
    check: Callable[[], None],
) -> None:
    """Run `target(*job)` per job in spawned processes; the last job item is its log path."""
    context = multiprocessing.get_context("spawn")
    active = []
    pending = iter(jobs)
    exhausted = False
    estimated_memory = max(1024, get_process_rss_mb(os.getpid()) * 2)
    try:
        while active or not exhausted:
            check()
            if active:
                estimated_memory = max(
                    estimated_memory,
                    *(get_process_rss_mb(process.pid) * 1.5 for process, _ in active),
                )
            while len(active) < workers and not exhausted:
                if active:
                    pending_memory = sum(
                        max(0, estimated_memory - get_process_rss_mb(process.pid))
                        for process, _ in active
                    )
                    if memory_headroom_mb() < estimated_memory + pending_memory:
                        break
                args = next(pending, None)
                if args is None:
                    exhausted = True
                    break
                process = context.Process(target=target, args=args)
                process.start()
                active.append((process, args[-1]))
            for process, log_path in active[:]:
                if process.exitcode is None:
                    continue
                process.join()
                active.remove((process, log_path))
                exitcode = process.exitcode
                process.close()
                if exitcode != 0:
                    raise RuntimeError(f"Corner worker exited with {exitcode}; log: {log_path}")
            if active:
                time.sleep(0.05)
        check()
    finally:
        for process, _log_path in active:
            if process.is_alive():
                process.terminate()
        for process, _log_path in active:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
