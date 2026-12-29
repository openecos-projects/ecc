"""Interactive tools keep the supervisor's timeout and process cleanup guarantees."""

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from chipcompiler.runtime.protocol.invocation import InvocationSpec
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner


def _invocation(cwd, script, timeout=1):
    return InvocationSpec(
        argv=(sys.executable, "-c", script),
        cwd=cwd,
        step_id="synthesis",
        step_kind="synthesis",
        capability="synthesis.rtl@1",
        tool_id="yosys",
        tool_version="unknown",
        attempt_id="attempt",
        invocation_id="interactive",
        timeout_sec=timeout,
    )


def test_partial_line_cannot_block_the_deadline(tmp_path):
    spec = _invocation(tmp_path, "import os,time; os.write(1, b'partial'); time.sleep(10)")
    report = ProcessManagedToolRunner(reply=lambda _: None).invoke(spec)
    assert (report.timed_out, report.signal_number, report.stdout_log_path.read_bytes()) == (
        True,
        signal.SIGTERM,
        b"partial",
    )
    assert report.termination_record["effective_stop_event_id"] == "stop_timeout_interactive"


def test_rejected_handshake_reaps_the_child(tmp_path):
    spec = _invocation(tmp_path, "import os,time; print(os.getpid(), flush=True); time.sleep(10)")
    pids = []

    def reject(line):
        pids.append(int(line))
        raise ValueError("invalid tool response")

    with pytest.raises(ValueError, match="invalid tool response"):
        ProcessManagedToolRunner(reply=reject).invoke(spec)
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker death signal and procfs")
@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGKILL])
def test_worker_cancellation_stops_the_separate_tool_group(tmp_path, stop):
    worker = """
import sys
from pathlib import Path
from chipcompiler.runtime.protocol.termination import in_step_worker
from chipcompiler.runtime.supervisor.managed import ProcessManagedToolRunner
from test.runtime.test_interactive_process import _invocation
with in_step_worker():
    ProcessManagedToolRunner().invoke(_invocation(Path(sys.argv[1]), sys.argv[2], timeout=30))
"""
    tool = """
import os, signal, time
from pathlib import Path
def stop(*args):
    Path("cleaned").touch()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
Path("ready").write_text(str(os.getpid()))
time.sleep(30)
"""
    parent = subprocess.Popen(
        [sys.executable, "-c", worker, str(tmp_path), tool], start_new_session=True
    )
    pid = None
    try:
        ready = tmp_path / "ready"
        deadline = time.monotonic() + 10
        while not ready.exists() or not ready.stat().st_size:
            assert parent.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        pid = int(ready.read_text())
        assert os.getpgid(pid) == pid
        os.killpg(parent.pid, stop)
        assert parent.wait(timeout=10) == -stop
        if stop == signal.SIGTERM:
            assert (tmp_path / "cleaned").exists()
        deadline = time.monotonic() + 5
        stat = Path(f"/proc/{pid}/stat")
        with suppress(FileNotFoundError, ProcessLookupError):
            while stat.read_text().rpartition(")")[2].split()[0] != "Z":
                assert time.monotonic() < deadline, "tool outlived the worker"
                time.sleep(0.01)
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait()
        if pid:
            with suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
