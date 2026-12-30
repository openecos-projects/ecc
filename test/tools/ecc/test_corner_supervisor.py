"""Supervise real spawned corner jobs; script wait/pipe races without timing sleeps."""

import json
import multiprocessing
import os
import signal
import time
from dataclasses import dataclass
from functools import partial
from multiprocessing.process import BaseProcess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.engine.step.worker.arbitration import _attach_d5_arbitration
from chipcompiler.runtime.protocol.termination import active_attempt_id, child_termination_collector
from chipcompiler.tools.ecc import corner_runner, corner_supervisor
from chipcompiler.tools.ecc.corner_supervisor import Corner, publish_completion
from chipcompiler.tools.ecc.design_input import DesignInputSpec
from chipcompiler.tools.registry import get_tool_manifest


def test_ecc_manifest_advertises_power_and_timing():
    manifest = get_tool_manifest("ecc")
    assert manifest is not None
    assert {"power.analysis@1", "power.emir@1", "timing.signoff@1"} <= set(manifest.capabilities)


def _outcome(records):
    return _attach_d5_arbitration(
        {}, attempt_id="current", returncode=1, step_committed=False, child_terminations=records
    )


@dataclass(frozen=True)
class _Job:
    supervision: Corner
    work_dir: Path
    feature_dir: Path
    log_path: Path
    liberty_key: tuple[str, ...] = ("slow.lib",)

    @property
    def label(self) -> str:
        return self.supervision.name


class _Native:
    fd = None

    def install_crash_handler(self, path, disable_core):
        return not path and disable_core

    def install_crash_handler_fd(self, fd, disable_core):
        assert not os.get_blocking(fd)
        self.fd = fd
        return disable_core and os.write(fd, b"guard") == 5

    def init_config(self, *, db_config, output_dir, feature_dir):
        self.mode = db_config
        self.root = output_dir.parent

    def init_techlef(self, _tech):
        pass

    def init_lefs(self, _lefs):
        pass

    def read_def(self, _path):
        return self.mode != "bootstrap-hang"

    def update_step_paths(self, **kwargs):
        pass

    def close(self):
        if self.fd is not None:
            os.write(self.fd, b"close")
        (self.root / "closing").touch()
        if self.mode == "teardown-exit":
            raise SystemExit(0)
        if self.mode == "teardown-_exit":
            os._exit(0)
        if self.mode == "teardown-error":
            os._exit(8)
        if self.mode.endswith("-hang"):
            time.sleep(30)


def _spawn_probe(*args):
    with patch.object(corner_runner, "ECCToolsModule", _Native):
        corner_runner._corner_pool_worker(*args)


def _probe(module, _job):
    if module.mode == "handler-exit":
        raise SystemExit(0)
    if module.mode == "handler-_exit":
        os._exit(0)
    if module.mode == "handler-hang":
        raise ValueError("handler failed")
    if module.fd is not None:
        os.write(module.fd, b"run")
    return (
        os.getpid(),
        os.environ["ECOS_ATTEMPT_ID"],
        os.environ["ECOS_INVOCATION_ID"],
        os.environ["ECOS_PASS_ID"],
    )


@pytest.fixture
def records(monkeypatch):
    children = {child.pid for child in multiprocessing.active_children()}
    monkeypatch.delenv("ECOS_CRASH_PIPE_FD", raising=False)
    monkeypatch.setenv("ECOS_ATTEMPT_ID", "stale")
    monkeypatch.setattr(corner_runner, "_corner_pool_worker", _spawn_probe)
    monkeypatch.setattr(corner_runner, "get_process_rss_mb", lambda _: 0)
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: 100000)
    with active_attempt_id("current"), child_termination_collector() as bucket:
        yield bucket
    assert {child.pid for child in multiprocessing.active_children()} == children


def _run(root, mode="ok", *, count=1, workers=1, analysis="sta"):
    design = DesignInputSpec(mode, "tech", ("lef",), "chip.def.gz", None, "chip")
    jobs = [
        _Job(
            Corner(analysis, f"slow{i}", "worst", "125"),
            root / f"work{i}",
            root / f"feature{i}",
            root / f"{i}.log",
        )
        for i in range(count)
    ]
    return corner_runner.run_corner_pool(design, _probe, jobs, workers, lambda: None)


def _facts(root, analysis, index, rc, status=None, *, cancelled=False):
    expected = {
        "attempt_id": "current",
        "invocation_id": f"{analysis}_corner_{index}",
        "tool_id": "ecc",
        "corner": f"slow{index}",
        "rc_corner": "worst",
        "temperature": "125",
        "log_path": str(root / f"{index}.log"),
        "raw_returncode": rc,
        "signal_number": -rc if rc < 0 else None,
        "sibling_cancelled": cancelled,
        "timed_out": False,
    }
    if status is not None:
        expected["tool_result_status"] = status
    if rc >= 0 and status != "ok":
        expected.update(
            domain_failure_code="sta.corner_failed", domain_failure_confidence="confirmed"
        )
    return expected


@pytest.mark.parametrize("count", [1, 3])
def test_spawn_rebinds_each_invocation_and_keeps_crash_pipe_through_close(
    tmp_path, records, monkeypatch, count
):
    reader, writer = os.pipe()
    try:
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)
        monkeypatch.setenv("ECOS_CRASH_PIPE_FD", str(writer))
        results = _run(tmp_path, count=count, analysis="power")
        assert os.read(reader, 128) == b"guard" + b"run" * count + b"close"
    finally:
        os.close(reader)
        os.close(writer)
    pid = results[0][0]
    assert results == [(pid, "current", f"power_corner_{i}", "power") for i in range(count)]
    assert records == [_facts(tmp_path, "power", i, 0, "ok") for i in range(count)]


@pytest.mark.parametrize(
    "mode", ["handler-exit", "handler-_exit", "teardown-exit", "teardown-_exit"]
)
def test_zero_exit_without_done_or_teardown_ack_is_not_success(tmp_path, records, mode):
    with pytest.raises(StepDiagnosticError, match="missing") as caught:
        _run(tmp_path, mode)
    assert caught.value.error.code == "sta.corner_failed"
    assert records == [_facts(tmp_path, "sta", 0, 0, "missing")]
    assert _outcome(records)["arbitration"]["primary_code"] == "sta.corner_failed"


def test_nonzero_teardown_fails_only_last_invocation(tmp_path, records):
    with pytest.raises(StepDiagnosticError, match=r"exited with 8.*1\.log"):
        _run(tmp_path, "teardown-error", count=2)
    assert records == [_facts(tmp_path, "sta", 0, 0, "ok"), _facts(tmp_path, "sta", 1, 8)]


@pytest.mark.parametrize("mode", ["bootstrap-hang", "handler-hang", "teardown-hang"])
def test_hung_native_teardown_is_reaped_even_on_bootstrap_failure(
    tmp_path, records, monkeypatch, mode
):
    monkeypatch.setattr(corner_runner, "_SHUTDOWN_TIMEOUT", 0.2)
    monkeypatch.setattr(
        corner_runner, "_reap_process", partial(corner_runner._reap_process, grace=0.3)
    )
    start = time.monotonic()
    with pytest.raises(StepDiagnosticError) as caught:
        _run(tmp_path, mode)
    assert time.monotonic() - start < 12
    assert (tmp_path / "closing").exists()
    assert caught.value.error.code == "step.killed"
    assert records == [_facts(tmp_path, "sta", 0, -signal.SIGTERM)]
    if mode != "teardown-hang":
        assert "Traceback" in (tmp_path / "0.log").read_text()


@pytest.mark.parametrize("key", [None, "attempt_id", "invocation_id", "pass_id", "tool_id"])
def test_bad_completion_recorded_once_before_close(tmp_path, records, monkeypatch, key):
    status = "invalid" if key else "missing"
    paths = []

    def tamper(invocation):
        path = invocation.result
        paths.append(path)
        payload = json.loads(path.read_text())
        if key:
            path.write_text(json.dumps({**payload, key: "other"}))
        else:
            path.unlink()
        return corner_supervisor.validate_completion(invocation)

    close = BaseProcess.close
    at_close = []

    def check_order(process):
        at_close.append(records.copy())
        close(process)

    monkeypatch.setattr(corner_runner, "validate_completion", tamper)
    monkeypatch.setattr(BaseProcess, "close", check_order)
    with pytest.raises(StepDiagnosticError, match=status) as caught:
        _run(tmp_path, count=2)
    assert caught.value.error.code == "sta.corner_failed"
    assert at_close == [records] == [[_facts(tmp_path, "sta", 0, 0, status)]]
    assert not paths[0].parent.parent.exists()


def _fake_context(monkeypatch, *processes, done=False):
    children = iter(processes)

    def spawn(*, target, args):
        if done:
            publish_completion(args[3])
        return next(children)

    context = Mock(Process=spawn)
    parent, child = Mock(), Mock()
    context.Pipe.return_value = (parent, child)
    parent.poll.return_value = done
    parent.recv.return_value = ("done", "answer")
    monkeypatch.setattr(corner_runner.multiprocessing, "get_context", lambda _: context)
    return parent, child


def _exited(rc):
    process = Mock(spec=BaseProcess, exitcode=rc, pid=999)
    process.is_alive.return_value = False
    return process


@pytest.mark.parametrize(
    "rc,code",
    [
        (-11, "tool.segfault"),
        (-9, "step.killed"),
        (1, "sta.corner_failed"),
        (0, "sta.corner_failed"),
    ],
)
@pytest.mark.parametrize("analysis", ["sta", "power", "harden"])
def test_corner_exits_recorded_before_close_and_arbitrated(
    tmp_path, records, monkeypatch, rc, code, analysis
):
    process = _exited(rc)
    _fake_context(monkeypatch, process)
    at_close = []
    process.close.side_effect = lambda: at_close.append(records.copy())
    with pytest.raises(StepDiagnosticError) as caught:
        _run(tmp_path, analysis=analysis)
    assert caught.value.error.code == code
    assert _outcome(records)["arbitration"]["primary_code"] == code
    assert (
        at_close
        == [records]
        == [[_facts(tmp_path, analysis, 0, rc, "missing" if rc == 0 else None)]]
    )


@pytest.mark.parametrize("count", [1, 2], ids=["shutdown", "handoff"])
@pytest.mark.parametrize("rc,code", [(-11, "tool.segfault"), (0, "sta.corner_failed")])
def test_broken_pipe_keeps_current_owner_and_primary_cause(
    tmp_path, records, monkeypatch, count, rc, code
):
    process = _exited(rc)
    parent, _ = _fake_context(monkeypatch, process, done=True)
    parent.send.side_effect = BrokenPipeError

    # The collector merges duplicate facts. Observe raw calls too: the old corner
    # must not have been marked successful before the failed send.
    record = Mock(wraps=corner_supervisor.record_child_termination)
    monkeypatch.setattr(corner_supervisor, "record_child_termination", record)
    with pytest.raises(StepDiagnosticError) as caught:
        _run(tmp_path, count=count)
    assert caught.value.error.code == code
    assert _outcome(records)["arbitration"]["primary_code"] == code
    expected = _facts(tmp_path, "sta", 0, rc, "missing" if rc == 0 else None)
    record.assert_called_once()
    assert records == [expected]
    (message,) = parent.send.call_args.args
    if count == 1:
        assert message is None
    else:
        assert message[1].invocation_id == "sta_corner_1"


@pytest.mark.parametrize("ack", [("closed", None), ("unknown", None), EOFError(), OSError()])
def test_final_drain_requires_closed_ack_when_sentinel_wins(tmp_path, records, monkeypatch, ack):
    parent, _ = _fake_context(monkeypatch, _exited(0), done=True)
    parent.poll.side_effect = [True, False, True]
    parent.recv.side_effect = [("done", "answer"), ack]
    if ack == ("closed", None):
        assert _run(tmp_path) == ["answer"]
        assert records == [_facts(tmp_path, "sta", 0, 0, "ok")]
    else:
        with pytest.raises(StepDiagnosticError, match="missing"):
            _run(tmp_path)
        assert records == [_facts(tmp_path, "sta", 0, 0, "missing")]
    parent.close.assert_called_once()


def test_shutdown_rechecks_evidence_after_ack(tmp_path, records, monkeypatch):
    parent, _ = _fake_context(monkeypatch, _exited(0), done=True)
    parent.recv.side_effect = [("done", "answer"), ("closed", None)]

    def validate_and_remove(invocation):
        status = corner_supervisor.validate_completion(invocation)
        invocation.result.unlink()
        return status

    monkeypatch.setattr(corner_runner, "validate_completion", validate_and_remove)
    with pytest.raises(StepDiagnosticError, match="missing"):
        _run(tmp_path)
    assert records == [_facts(tmp_path, "sta", 0, 0, "missing")]


@pytest.mark.parametrize(
    "rc,code,ack,status",
    [
        (-11, "tool.segfault", EOFError(), "missing"),
        (-11, "tool.segfault", ("closed", None), "ok"),
        pytest.param(-9, "step.killed", ("closed", None), "ok", id="ack-after-join"),
    ],
)
def test_crash_cleanup_checks_sibling_shutdown_ack(
    tmp_path, records, monkeypatch, rc, code, ack, status
):
    primary, sibling = _exited(None), _exited(None)
    primary_conn, sibling_conn = Mock(), Mock()
    primary_conn.poll.return_value = False
    sibling_conn.poll.return_value = True
    sibling_conn.recv.side_effect = [("done", "answer"), ack]

    def spawn(*, target, args):
        invocation = args[3]
        if invocation.invocation_id == "sta_corner_0":
            return primary
        publish_completion(invocation)
        return sibling

    def poll_shutdown():
        # The primary dies while the sibling's shutdown ACK is still pending.
        primary.exitcode = rc
        return sibling.exitcode is not None

    def shutdown(message):
        assert message is None
        if rc == -9:
            sibling_conn.poll.side_effect = poll_shutdown
            sibling.is_alive.side_effect = lambda: sibling.exitcode is None
            sibling.join.side_effect = lambda timeout: setattr(sibling, "exitcode", 0)
        else:
            primary.exitcode = rc
            sibling.exitcode = 0

    sibling_conn.send.side_effect = shutdown
    context = Mock(Process=spawn)
    context.Pipe.side_effect = [(primary_conn, Mock()), (sibling_conn, Mock())]
    monkeypatch.setattr(corner_runner.multiprocessing, "get_context", lambda _: context)
    monkeypatch.setattr(corner_runner, "wait", lambda *args, **kwargs: [sibling_conn])
    record = Mock(wraps=corner_supervisor.record_child_termination)
    monkeypatch.setattr(corner_supervisor, "record_child_termination", record)

    with pytest.raises(StepDiagnosticError) as caught:
        _run(tmp_path, count=2, workers=2)
    assert caught.value.error.code == code
    assert record.call_count == 2
    assert records == [_facts(tmp_path, "sta", 0, rc), _facts(tmp_path, "sta", 1, 0, status)]
    assert _outcome(records)["arbitration"]["primary_code"] == code


def test_sibling_kill_does_not_override_cause(tmp_path, records, monkeypatch):
    primary = _exited(1)
    sibling = _exited(None)
    sibling.is_alive.return_value = True
    sibling.kill.side_effect = lambda: setattr(sibling, "exitcode", -9)
    _fake_context(monkeypatch, primary, sibling)
    with pytest.raises(StepDiagnosticError) as caught:
        _run(tmp_path, count=2, workers=2)
    assert caught.value.error.code == "sta.corner_failed"
    sibling.terminate.assert_called_once()
    sibling.kill.assert_called_once()
    assert records == [
        _facts(tmp_path, "sta", 0, 1),
        _facts(tmp_path, "sta", 1, -9, cancelled=True),
    ]
    assert _outcome(records)["raw_returncode"] == 1
    assert _outcome(records)["arbitration"]["primary_code"] == "sta.corner_failed"


def test_start_failure_closes_both_endpoints_and_process(tmp_path, records, monkeypatch):
    process = _exited(None)
    process.start.side_effect = OSError("spawn failed")
    parent, child = _fake_context(monkeypatch, process)
    with pytest.raises(OSError, match="spawn failed"):
        _run(tmp_path)
    for handle in (parent, child, process):
        handle.close.assert_called_once()
    assert not records
