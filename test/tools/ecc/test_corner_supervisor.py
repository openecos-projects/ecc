import json
import os
from multiprocessing import Process
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chipcompiler.diagnostics.model import StepDiagnosticError
from chipcompiler.engine.step.worker.arbitration import _attach_d5_arbitration
from chipcompiler.tools.ecc import corner_runner, corner_supervisor
from chipcompiler.tools.ecc.corner_supervisor import Corner, Invocation, finish_corner
from chipcompiler.tools.protocol import active_attempt_id, child_termination_collector
from chipcompiler.tools.registry import get_tool_manifest


def test_ecc_manifest_advertises_power_and_timing():
    manifest = get_tool_manifest("ecc")
    assert manifest is not None
    assert {"power.analysis@1", "power.emir@1", "timing.signoff@1"} <= set(manifest.capabilities)


def _outcome(records):
    return _attach_d5_arbitration(
        {}, attempt_id="current", returncode=1, step_committed=False, child_terminations=records
    )


@pytest.mark.parametrize(
    "rc,code",
    [
        (-11, "tool.segfault"),
        (-9, "step.killed"),
        (1, "sta.corner_failed"),
        (0, "sta.corner_failed"),
    ],
)
@pytest.mark.parametrize("analysis", ["sta", "power"])
def test_corner_exits_recorded_before_close_and_arbitrated(
    tmp_path, monkeypatch, rc, code, analysis
):
    with active_attempt_id("current"), child_termination_collector() as records:

        def close():
            assert len(records) == 1

        process = Mock(spec=Process, exitcode=rc, pid=999, close=close)
        context = SimpleNamespace(Process=lambda **_: process)
        monkeypatch.setattr(corner_runner.multiprocessing, "get_context", lambda _: context)
        log = tmp_path / "corner.log"
        job = {"supervision": Corner(analysis, "slow", "worst", "125")}
        with pytest.raises(StepDiagnosticError) as caught:
            corner_runner.run_corner_processes(lambda: None, [("", "", job, log)], 1, lambda: None)

    assert caught.value.error.code == code
    assert _outcome(records)["arbitration"]["primary_code"] == code
    (record,) = records
    expected = {
        "attempt_id": "current",
        "invocation_id": f"{analysis}_corner_0",
        "corner": "slow",
        "rc_corner": "worst",
        "temperature": "125",
        "log_path": str(log),
        "raw_returncode": rc,
        "signal_number": -rc if rc < 0 else None,
        "sibling_cancelled": False,
    }
    assert {key: record.get(key) for key in expected} == expected
    if rc == 0:
        assert record["tool_result_status"] == "missing"


def test_completion_requires_matching_attempt_and_invocation(tmp_path, monkeypatch):
    monkeypatch.setenv("ECOS_ATTEMPT_ID", "current")
    monkeypatch.setenv("ECOS_INVOCATION_ID", "parent")
    monkeypatch.setenv("ECOS_PASS_ID", "parent")
    current = Invocation(
        "current", "sta_corner_1", Corner("sta", "fast"), "fast.log", tmp_path / "result.json"
    )
    process = SimpleNamespace(exitcode=0, close=lambda: None)
    corner_supervisor._execute(lambda: None, (), current, None)
    result = json.loads(current.result.read_text())
    with active_attempt_id("current"), child_termination_collector() as records:
        finish_corner(process, current)
        assert records[0]["tool_result_status"] == "ok"
    for key in ("attempt_id", "invocation_id", "pass_id", "tool_id"):
        current.result.write_text(json.dumps({**result, key: "other"}))
        with pytest.raises(StepDiagnosticError, match="invalid"):
            finish_corner(process, current)


def test_sibling_kill_does_not_override_cause(tmp_path):
    primary = Invocation("current", "sta_corner_0", Corner("sta", "slow"), "s.log", tmp_path / "s")
    sibling = Invocation("current", "sta_corner_1", Corner("sta", "fast"), "f.log", tmp_path / "f")
    with active_attempt_id("current"), child_termination_collector() as records:
        with pytest.raises(StepDiagnosticError):
            finish_corner(SimpleNamespace(exitcode=1, close=lambda: None), primary)
        finish_corner(SimpleNamespace(exitcode=-9, close=lambda: None), sibling, cancelled=True)
    assert records[1]["sibling_cancelled"] is True
    assert _outcome(records)["raw_returncode"] == 1
    assert _outcome(records)["arbitration"]["primary_code"] == "sta.corner_failed"


def _spawned_probe(job, log):
    from chipcompiler.tools.ecc.native_guard import install_native_crash_guard

    def install(fd, disable_core):
        assert not os.get_blocking(fd)
        return disable_core and os.write(fd, b"guard") == 5

    install_native_crash_guard(SimpleNamespace(install_crash_handler_fd=install), tool_id="ecc")
    log.write_text(f"{os.environ['ECOS_ATTEMPT_ID']}/{os.environ['ECOS_INVOCATION_ID']}")
    if job["early_exit"]:
        raise SystemExit(0)


@pytest.mark.parametrize("early_exit", [True, False])
def test_spawn_transfers_crash_pipe_and_only_normal_return_completes(
    tmp_path, monkeypatch, early_exit
):
    reader, writer = os.pipe()
    log = tmp_path / "probe.log"
    job = {"supervision": Corner("power", "slow"), "early_exit": early_exit}
    try:
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)
        monkeypatch.setenv("ECOS_CRASH_PIPE_FD", str(writer))
        with active_attempt_id("current"), child_termination_collector() as records:

            def run():
                corner_runner.run_corner_processes(_spawned_probe, [(job, log)], 1, lambda: None)

            if early_exit:
                with pytest.raises(StepDiagnosticError, match="missing"):
                    run()
            else:
                run()
        assert os.read(reader, 16) == b"guard"
        assert log.read_text() == "current/power_corner_0"
        assert records[0]["raw_returncode"] == 0
        assert records[0]["tool_result_status"] == ("missing" if early_exit else "ok")
    finally:
        os.close(reader)
        os.close(writer)
