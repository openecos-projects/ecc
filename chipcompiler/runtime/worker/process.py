"""Small process primitives for one-shot native workers."""

import json
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from chipcompiler.runtime.worker.signals import arm_parent_death_signal
from chipcompiler.utility.file import write_text_atomic

_POLL_SECONDS = 1.0
_TERMINATE_TIMEOUT_SECONDS = 5.0
_DEFAULT_WATCHDOG_STARTUP_TIMEOUT_SECONDS = 30.0
_WATCHDOG_STARTUP_TIMEOUT_ENV = "ECC_WORKER_STARTUP_TIMEOUT_S"
_PROC_ROOT = Path("/proc")


def _watchdog_startup_timeout_seconds() -> float:
    raw = os.environ.get(_WATCHDOG_STARTUP_TIMEOUT_ENV)
    if raw is None:
        return _DEFAULT_WATCHDOG_STARTUP_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_WATCHDOG_STARTUP_TIMEOUT_SECONDS
    if not math.isfinite(parsed) or parsed <= 0.0:
        return _DEFAULT_WATCHDOG_STARTUP_TIMEOUT_SECONDS
    return parsed


def worker_command(module: str) -> list[str]:
    if getattr(sys, "frozen", False):
        if module == "chipcompiler.engine.workspace.edit.worker":
            return [sys.executable, "--layout-edit-worker"]
        return [sys.executable, "--ecc-worker", module]
    return [sys.executable, "-m", module]


def read_result(result_path: Path) -> dict | None:
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def write_result_atomic(result_path: Path, result: dict) -> None:
    result_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(result_path, json.dumps(result))


def _signal_process_group(process: subprocess.Popen, sig: int) -> None:
    if os.name == "posix" and process.pid:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, sig)
    elif process.poll() is None:
        if sig == signal.SIGTERM:
            process.terminate()
        else:
            process.kill()


def _linux_process_group_has_live_members(pgid: int) -> bool:
    """Whether /proc reports a non-zombie member of *pgid*."""
    try:
        for entry in _PROC_ROOT.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text(encoding="utf-8")
            except OSError:
                continue
            # comm is parenthesized and may itself contain ')' or spaces.
            _prefix, separator, fields = stat.rpartition(")")
            if not separator:
                continue
            columns = fields.split()
            if len(columns) < 3:
                continue
            state = columns[0]
            try:
                member_pgid = int(columns[2])
            except ValueError:
                continue
            if member_pgid == pgid and state != "Z":
                return True
    except OSError:
        # killpg already established that the group exists. If procfs cannot
        # be read, preserve the conservative wait-and-kill behavior.
        return True
    return False


def _process_group_exists(process: subprocess.Popen) -> bool:
    if os.name != "posix" or not process.pid:
        return process.poll() is None
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    if sys.platform == "linux":
        # A zombie still answers killpg(..., 0), but needs no SIGKILL and must
        # not consume the grace period after its SIGTERM handler has exited.
        return _linux_process_group_has_live_members(process.pid)
    return True


def terminate_process_group(process: subprocess.Popen) -> None:
    """Terminate the whole group, including descendants left by an exited leader."""
    if os.name != "posix":
        _signal_process_group(process, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=_TERMINATE_TIMEOUT_SECONDS)
        if process.poll() is None:
            process.kill()
        process.wait()
        return

    deadline = time.monotonic() + _TERMINATE_TIMEOUT_SECONDS
    _signal_process_group(process, signal.SIGTERM)
    while _process_group_exists(process) and time.monotonic() < deadline:
        process.poll()
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    if _process_group_exists(process):
        _signal_process_group(process, signal.SIGKILL)
    process.wait()


def spawn(
    module: str,
    payload: dict,
    *,
    result_path: Path,
    stdout=None,
    cwd: str | None = None,
) -> subprocess.Popen:
    result_path = result_path.resolve()
    result_path.unlink(missing_ok=True)
    process = subprocess.Popen(
        worker_command(module),
        stdin=subprocess.PIPE,
        stdout=stdout,
        stderr=subprocess.STDOUT,
        cwd=cwd,
        env={k: v for k, v in os.environ.items() if not k.startswith("ECC_REPLAY_")},
        start_new_session=(os.name == "posix"),
    )
    try:
        if process.stdin is None:
            raise RuntimeError("worker stdin is unavailable")
        worker_payload = {
            **payload,
            "result_path": str(result_path),
            "parent_pid": os.getpid(),
        }
        with process.stdin:
            process.stdin.write(json.dumps(worker_payload).encode("utf-8"))
    except BaseException:
        terminate_process_group(process)
        raise
    return process


def poll_until_exit(
    process: subprocess.Popen,
    *,
    result_path: Path,
    on_poll: Callable[[dict | None], None] | None = None,
    cancel: Callable[[], None] | None = None,
) -> int:
    while process.poll() is None:
        if cancel is not None:
            cancel()
        if on_poll is not None:
            on_poll(read_result(result_path))
        time.sleep(_POLL_SECONDS)
    if on_poll is not None:
        on_poll(read_result(result_path))
    return process.wait()


def _parent_death_watchdog(worker_pid: int, channel) -> None:
    """Dedicated parent-death watchdog isolated from graceful worker SIGTERM (P0-N05).

    Runs in its own session (`os.setsid()`) and arms PR_SET_PDEATHSIG with SIGUSR1 so that
    normal graceful `terminate_process_group()` SIGTERM sent to the worker's process group
    NEVER hits this watchdog or converts graceful stop into immediate SIGKILL!
    """
    with suppress(OSError):
        os.setsid()

    def kill_worker_group(_signum=None, _frame=None):
        with suppress(ProcessLookupError):
            os.killpg(worker_pid, signal.SIGKILL)
        os._exit(0)

    # Ignore SIGTERM; only parent-death SIGUSR1 or broken control channel triggers SIGKILL cleanup.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGUSR1, kill_worker_group)
    arm_parent_death_signal(worker_pid, death_signal=signal.SIGUSR1)
    with suppress(BrokenPipeError, EOFError):
        channel.send(None)
    try:
        channel.recv()
    except EOFError:
        kill_worker_group()
    channel.close()


def _start_parent_death_watchdog():
    import multiprocessing

    parent_channel, child_channel = multiprocessing.Pipe(duplex=True)
    process = multiprocessing.get_context("spawn").Process(
        target=_parent_death_watchdog, args=(os.getpid(), child_channel), daemon=True
    )
    try:
        process.start()
    except BaseException:
        parent_channel.close()
        child_channel.close()
        raise
    child_channel.close()
    try:
        startup_timeout = _watchdog_startup_timeout_seconds()
        if not parent_channel.poll(startup_timeout):
            process.kill()
            process.join()
            raise RuntimeError(f"worker watchdog did not arm within {startup_timeout:g} seconds")
        parent_channel.recv()
    except BaseException:
        parent_channel.close()
        raise
    return process, parent_channel


def _stop_parent_death_watchdog(watchdog) -> None:
    process, channel = watchdog
    with suppress(BrokenPipeError, EOFError):
        channel.send(None)
    channel.close()
    process.join(timeout=5.0)
    if process.is_alive():
        process.terminate()
        process.join()
    process.close()


def worker_main(handler: Callable[[dict, dict, Callable[[], None]], bool]) -> int:
    payload = json.loads(sys.stdin.read())
    watchdog = None
    if sys.platform == "linux":
        arm_parent_death_signal(payload["parent_pid"])
        watchdog = _start_parent_death_watchdog()
    try:
        result_path = Path(payload["result_path"])
        result = {
            "attempt_id": payload["attempt_id"],
            "ok": False,
            "done": False,
            "error": None,
            "events": [],
        }

        def flush() -> None:
            write_result_atomic(result_path, result)

        try:
            result["ok"] = handler(payload, result, flush) is True
        except (Exception, SystemExit) as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
        result["done"] = True
        flush()
        return 0 if result["ok"] else 1
    finally:
        if watchdog is not None:
            _stop_parent_death_watchdog(watchdog)
