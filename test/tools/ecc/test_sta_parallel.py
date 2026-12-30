import json
import multiprocessing
import os
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from chipcompiler.data import Workspace
from chipcompiler.tools.ecc import corner_runner, runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import database_type
from chipcompiler.tools.ecc.execution import parallel as sta
from chipcompiler.tools.ecc.sta_artifacts import record_sta_published_corners
from chipcompiler.tools.ecc.sta_qor import sta_artifact_directory
from test.tools.ecc.sta_requests import sta_config


def _guarded_worker(connection, stale_parent):
    import ctypes

    if stale_parent:
        multiprocessing.parent_process = lambda: SimpleNamespace(pid=-1)
    corner_runner.arm_parent_death_signal()
    value = ctypes.c_int()
    assert ctypes.CDLL(None).prctl(2, ctypes.byref(value), 0, 0, 0) == 0
    connection.send(value.value)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
@pytest.mark.parametrize("stale_parent", [False, True])
def test_worker_arms_parent_death_signal_and_closes_startup_race(stale_parent):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_guarded_worker, args=(sender, stale_parent))
    try:
        process.start()
        process.join(timeout=15)
        assert process.exitcode == (-signal.SIGKILL if stale_parent else 0)
        if not stale_parent:
            assert receiver.poll(1)
            assert receiver.recv() == signal.SIGKILL
    finally:
        if process.is_alive():
            assert process.pid is not None
            assert process.pid is not None
            os.kill(process.pid, signal.SIGKILL)
            process.join()
        process.close()
        receiver.close()
        sender.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
def test_explicit_parent_pid_mismatch_kills_corner_process():
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from chipcompiler.engine.worker import arm_parent_death_signal; "
            "arm_parent_death_signal(1)",
        ]
    )

    assert process.wait(timeout=10) == -signal.SIGKILL


def _guarded_slow_worker(connection):
    corner_runner.arm_parent_death_signal()
    connection.send(os.getpid())
    time.sleep(30)


def _guarded_parent(connection):
    corner_runner.arm_parent_death_signal()
    worker = multiprocessing.get_context("spawn").Process(
        target=_guarded_slow_worker, args=(connection,)
    )
    worker.start()
    worker.join()


def _parent_death_supervisor(connection, death_signal):
    import ctypes

    # Adopt and reap the orphan in this isolated process, not in the test runner.
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    receiver, sender = multiprocessing.get_context("spawn").Pipe(duplex=False)
    parent = multiprocessing.get_context("spawn").Process(target=_guarded_parent, args=(sender,))
    parent.start()
    worker_pid = None
    reaped = False
    try:
        assert receiver.poll(15)
        worker_pid = receiver.recv()
        assert parent.pid is not None
        os.kill(parent.pid, death_signal)
        parent.join(timeout=5)
        assert parent.exitcode == -death_signal
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            pid, status = os.waitpid(worker_pid, os.WNOHANG)
            if pid:
                reaped = True
                connection.send(os.waitstatus_to_exitcode(status))
                return
            time.sleep(0.05)
        raise AssertionError("STA worker survived parent termination")
    finally:
        if parent.is_alive():
            parent.kill()
            parent.join()
        if worker_pid is not None and not reaped:
            os.kill(worker_pid, signal.SIGKILL)
            os.waitpid(worker_pid, 0)
        parent.close()
        receiver.close()
        sender.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
@pytest.mark.parametrize("death_signal", [signal.SIGTERM, signal.SIGKILL])
def test_terminating_rpc_parent_kills_corner_worker(death_signal):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    supervisor = context.Process(target=_parent_death_supervisor, args=(sender, death_signal))
    try:
        supervisor.start()
        supervisor.join(timeout=25)
        assert supervisor.exitcode == 0
        assert receiver.poll(1)
        assert receiver.recv() == -signal.SIGKILL
    finally:
        if supervisor.is_alive():
            supervisor.kill()
            supervisor.join()
        supervisor.close()
        receiver.close()
        sender.close()


def _workspace(tmp_path):
    return SimpleNamespace(directory=tmp_path / "workspace", config={"db": "db.json"})


def test_worker_setting_applies_to_every_workspace_sta_step(tmp_path, monkeypatch, ics55_signoff):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("ECC_THREADS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(32)), raising=False)
    workspace = _workspace(tmp_path)
    config_path = tmp_path / "sta.json"
    workspace.config["sta"] = config_path
    config_path.write_text("{}")
    step: Any = SimpleNamespace(tool="ecc", name="sta")
    assert sta.sta_workers(workspace, step) == 1
    monkeypatch.setenv("ECOS_AGENT_STA_WORKERS", "4")
    config = sta_config()
    config_path.write_text(json.dumps(config))
    assert sta.sta_workers(workspace, step) == 5
    del config["max_parallel_corners"]
    config_path.write_text(json.dumps(config))
    assert sta.sta_workers(workspace, step) == 5
    for value in (1, 2, 3, 4, 13, 16):
        config = sta_config(max_parallel_corners=value)
        config_path.write_text(json.dumps(config))
        assert sta.sta_workers(workspace, step) == min(value, len(ics55_signoff))
    for value in (0, -1, True, 2.5, "2"):
        config_path.write_text(json.dumps({"max_parallel_corners": value}))
        with pytest.raises(ValueError, match="positive integer"):
            sta.sta_workers(workspace, step)
    step.name = "harden"
    assert sta.sta_workers(workspace, step) == 1


@pytest.mark.parametrize(
    ("signoff", "cpu_count", "expected"),
    [
        ([{"MAX": ["Cworst", "RCworst"]}, {"MIN": ["Cbest"]}], 32, 3),
        ([{"MAX": [f"RC{index}" for index in range(17)]}], 32, 17),
        ([{"MAX": [f"RC{index}" for index in range(17)]}], 8, 8),
        ([], 32, 1),
    ],
)
def test_worker_limit_tracks_configured_signoff_jobs(
    tmp_path, monkeypatch, signoff, cpu_count, expected
):
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(sta_config(max_parallel_corners=32, signoff=signoff)))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "cpu_count", lambda: cpu_count)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(32)), raising=False)
    workspace = SimpleNamespace(config={"sta": config_path})
    step = SimpleNamespace(tool="ecc", name="sta")
    assert sta.sta_workers(workspace, step) == expected


def test_non_linux_keeps_serial_default(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    workspace = _workspace(tmp_path)
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(sta_config(max_parallel_corners=13)))
    workspace.config["sta"] = config_path
    step: Any = SimpleNamespace(tool="ecc", name="sta")
    assert sta.sta_workers(workspace, step) == 1


@pytest.mark.skipif(not hasattr(os, "sched_getaffinity"), reason="CPU affinity unavailable")
def test_cpu_affinity_limits_corner_concurrency(tmp_path, monkeypatch):
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(sta_config(max_parallel_corners=13)))
    workspace: Any = SimpleNamespace(config={"sta": config_path})
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {0})
    assert sta.sta_workers(workspace, SimpleNamespace(tool="ecc", name="sta")) == 1


def test_env_threads_caps_sta_worker_count(tmp_path, monkeypatch):
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(sta_config(max_parallel_corners=13)))
    workspace: Any = SimpleNamespace(config={"sta": config_path})
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("ECC_THREADS", "2")
    assert sta.sta_workers(workspace, SimpleNamespace(tool="ecc", name="sta")) == 2


@pytest.mark.parametrize("workers", [1, 2, 3, 4, 13, 16])
def test_cli_tool_dispatch_uses_the_sta_config(tmp_path, monkeypatch, workers, ics55_signoff):
    config_path = tmp_path / "sta.json"
    config = sta_config(max_parallel_corners=workers)
    config_path.write_text(json.dumps(config))
    workspace: Any = SimpleNamespace(config={"sta": config_path})
    step: Any = SimpleNamespace(name="sta", tool="ecc")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("ECC_THREADS", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(32)), raising=False)
    monkeypatch.setattr(runner, "is_eda_exist", lambda: True)
    calls = []
    monkeypatch.setattr(runner, "run_sta", lambda **_: calls.append(1) or True)
    monkeypatch.setattr(runner, "run_parallel_sta", lambda *args: calls.append(args[-1]) or True)
    assert runner.run_step(workspace, step) is True
    assert calls == [min(workers, len(ics55_signoff))]


@pytest.mark.parametrize("fail", [False, True])
def test_full_corner_barrier_isolates_jobs_and_publishes_only_after_success(
    tmp_path, monkeypatch, fail
):
    workspace = _workspace(tmp_path)
    step: Any = SimpleNamespace(log=SimpleNamespace(dir=tmp_path / "log"))
    from chipcompiler.utility.binary_v3_toc import inspect_binary_v3

    path = tmp_path / "design.edb"
    database_type().create_empty().write_binary(path)
    toc = inspect_binary_v3(path)

    def prepare():
        return path, toc

    proxy = sta._ParallelTiming(prepare, workspace, step, 2, 13, tmp_path / "temporary")
    originals: list[dict[str, Any]] = [
        dict(
            work_dir=tmp_path / "shared",
            report_dir=tmp_path / "report" / str(index),
            feature_dir=tmp_path / "feature" / str(index),
            corner=str(index),
            lib_paths=["lib"],
            min_lib_paths=[f"macro_{index}_min.lib"],
            spef_path="spef",
            sdc_path=tmp_path / "sdc" / f"{index}.sdc",
            config="sta.json",
        )
        for index in range(13)
    ]
    (tmp_path / "sdc").mkdir()
    for job in originals:
        job["sdc_path"].write_text(f"# corner {job['corner']}\n")
    calls = []

    def run(_target, jobs, workers, check, *, initial_memory_mb):
        assert 0xB in sta._STA_CHUNKS
        assert (
            initial_memory_mb == sum(toc.chunks[k].raw_bytes for k in sta._STA_CHUNKS) * 4 / 1024**2
        )
        calls.append(jobs)
        assert workers == 2
        assert len(jobs) == 13
        assert len({job[2]["work_dir"] for job in jobs}) == 13
        for original, (_, _, job, _) in zip(originals, jobs, strict=True):
            keys = ("corner", "lib_paths", "min_lib_paths", "spef_path", "sdc_path")
            assert {key: job[key] for key in keys} == {key: original[key] for key in keys}
            assert job["sdc_path"].read_text() == f"# corner {job['corner']}\n"
            assert not original["report_dir"].exists()
            for key in ("report_dir", "feature_dir"):
                (job[key] / "result.json").write_text(job["corner"])
        if fail:
            raise RuntimeError("corner failed")
        check()

    monkeypatch.setattr(sta, "run_corner_processes", run)
    for job in originals[:-1]:
        proxy.run_timing({}, **job)
    assert not calls
    if fail:
        with pytest.raises(RuntimeError, match="corner failed"):
            proxy.run_timing({}, **originals[-1])
        assert not (tmp_path / "report").exists()
    else:
        proxy.run_timing({}, **originals[-1])
        for job in originals:
            assert (job["feature_dir"] / "result.json").read_text() == job["corner"]
    assert len(calls) == 1


@pytest.mark.parametrize("invalid_bundle", [False, True])
def test_failed_validation_clears_stale_corner_and_aggregate(tmp_path, monkeypatch, invalid_bundle):
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, "sta", None, None)
    build_step_space(step)
    assert step.report.dir is not None
    notes = step.report.dir / "notes_2026/review/baseline.sdf.gz"
    notes.parent.mkdir(parents=True)
    notes.write_text("review")
    item = dict(corner="MAX", temperature=125, rcx_corner="rcworst")
    corners = []
    for root, filename in (
        (step.report.dir, "qor_summary.rpt"),
        (step.feature.dir, "qor_summary.json"),
    ):
        directory = sta_artifact_directory(root, "MAX", 125, "rcworst")
        assert directory is not None
        directory.mkdir(parents=True)
        (directory / filename).write_text("old")
        corners.append(directory)
    aggregate = step.analysis.qor_metrics
    assert aggregate is not None
    aggregate.write_text("old")
    monkeypatch.setattr(runner, "collect_sta_signoff_items", lambda *_: [item])
    monkeypatch.setattr(runner, "get_eda_instance", lambda *_: Mock())
    monkeypatch.setattr(runner, "run_prepared_sta", lambda *_, **kwargs: False)
    if invalid_bundle:
        bundle = tmp_path / "invalid.edb"
        bundle.write_bytes(b"invalid magic".ljust(64))
        step.input.db = bundle
        with pytest.raises(ValueError, match="Invalid STA Binary v3 bundle"):
            runner.run_parallel_sta(workspace, step, None, 2)
    else:
        assert runner.run_parallel_sta(workspace, step, None, 2) is False
    assert not any(path.exists() for path in [*corners, aggregate])
    assert notes.read_text() == "review"
    assert step.data.dir is not None and not list(step.data.dir.glob("ecc-sta-*"))


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("outcome", ["success", "failure", "crash"])
def test_sta_isolates_results_from_startup_through_publication(
    tmp_path, monkeypatch, workers, outcome
):
    workspace = Workspace(directory=tmp_path)
    step = build_step(workspace, "sta", None, None)
    build_step_space(step)
    root = step.directory
    assert root is not None
    config = tmp_path / "sta.json"
    config.write_text(json.dumps(sta_config(signoff=[{"MAX": ["Cworst"]}])))
    workspace.config["sta"] = config
    record_sta_published_corners(step, ["REMOVED_125/RCworst"])
    stale = root / "report/REMOVED_125/RCworst"
    stale.mkdir(parents=True)
    (stale / "qor_summary.rpt").write_text("old")
    notes = [
        root / "report/notes/review/README.md",
        root / "report/notes_2026/review/baseline.sdf.gz",
        root / "feature/notes_2026/review/qor_summary.json",
    ]
    for path in notes:
        path.parent.mkdir(parents=True)
        path.write_text("review")
    log = root / "log/sta-corner-0.log"
    results = [
        root / "feature/sta.db.json",
        root / "analysis/qor_metrics.json",
        root / "checklist.json",
    ]
    for path in [log, *results]:
        path.write_text("old")

    def initialize(*args, **kwargs):
        assert not any(path.exists() for path in [stale.parent, log, *results])
        return Mock()

    corner = root / "report/MAX_125/Cworst/qor_summary.rpt"

    def execute(*args, **kwargs):
        log.write_text("current diagnostics")
        corner.parent.mkdir(parents=True)
        corner.write_text("new")
        for path in results:
            path.write_text("new")
        if outcome == "crash":
            raise RuntimeError("corner crashed")
        return outcome == "success"

    def run():
        if workers == 1:
            return runner.run_sta(workspace, step)
        return runner.run_parallel_sta(workspace, step, None, workers)

    monkeypatch.setattr(runner, "get_eda_instance", initialize)
    monkeypatch.setattr(runner, "collect_sta_signoff_items", lambda *_: [{}])
    monkeypatch.setattr(runner, "run_prepared_sta", execute)
    if outcome == "crash":
        with pytest.raises(RuntimeError, match="corner crashed"):
            run()
    else:
        assert run() is (outcome == "success")
    assert all(path.read_text() == "review" for path in notes)
    assert log.read_text() == "current diagnostics"
    published = [corner, *results]
    assert [p for p in published if p.exists()] == (published if outcome == "success" else [])


def _slow_worker(_db, _snapshot, _job, log_path):
    Path(log_path).write_text("started")
    time.sleep(30)


def _short_worker(_db, _snapshot, _job, log_path):
    Path(log_path).write_text("started")
    time.sleep(0.1)


def test_serial_sta_reports_each_corner_around_native_execution(monkeypatch, capsys):
    def run(_module, _context, **job):
        print(f"timing {job['corner']}")

    ticks = iter([0.0, 1.0, 1.0, 3.0])
    monkeypatch.setattr(sta, "time", SimpleNamespace(monotonic=ticks.__next__))
    monkeypatch.setattr(sta, "run_timing_corner", run)
    execute = sta.serial_timing_runner(object(), 2)
    execute({}, corner="MAX_125/Cworst")
    execute({}, corner="MIN_m40/Cbest")
    assert capsys.readouterr().out.splitlines() == [
        "[progress] corners 0/2 completed (active: MAX_125/Cworst)",
        "timing MAX_125/Cworst",
        "[progress] corners 1/2 completed (latest: MAX_125/Cworst 1.0s)",
        "[progress] corners 1/2 completed (active: MIN_m40/Cbest)",
        "timing MIN_m40/Cbest",
        "[progress] corners 2/2 completed (latest: MIN_m40/Cbest 2.0s)",
    ]


def _logging_worker(release, _snapshot, _job, log_path):
    with log_path.open("a") as stream:
        stream.write("loading\npropagating clocks\n  \n")
    assert release.wait(15)


def test_worker_heartbeat_samples_fresh_output_then_elapsed_time(tmp_path, capsys):
    log = tmp_path / "sta-corner-0.log"
    log.write_text("old result\n")
    release = multiprocessing.get_context("spawn").Event()
    lines = []

    def check():
        lines.extend(capsys.readouterr().out.splitlines())
        if any("propagating clocks" in line for line in lines[:-1]):
            release.set()

    jobs = [(release, None, {"corner": "MAX_125/Cworst"}, log)]
    corner_runner.run_corner_processes(_logging_worker, jobs, 1, check, heartbeat_interval=0.01)
    assert log.read_text() == "loading\npropagating clocks\n  \n"
    assert lines[0] == "[progress] corners 0/1 completed (active: MAX_125/Cworst)"
    sample = "[progress] corners 0/1 completed (active: MAX_125/Cworst; propagating clocks)"
    assert lines.count(sample) == 1
    assert lines[-2].startswith("[progress] corners 0/1 completed (active: MAX_125/Cworst ")
    assert lines[-1].startswith("[progress] corners 1/1 completed (latest: MAX_125/Cworst ")


@pytest.mark.parametrize("headroom, expected", [(0, 1), (2048, 2), (100000, 3)])
def test_memory_headroom_limits_dispatch(tmp_path, monkeypatch, headroom, expected, capsys):
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: headroom)
    monkeypatch.setattr(corner_runner, "get_process_rss_mb", lambda _: 0)
    maximum = 0

    def check():
        nonlocal maximum
        maximum = max(maximum, len(multiprocessing.active_children()))

    tasks = [(None, None, None, tmp_path / f"{index}.log") for index in range(5)]
    corner_runner.run_corner_processes(_short_worker, tasks, 3, check)
    assert maximum == expected
    assert len(list(tmp_path.glob("*.log"))) == 5
    assert [line.split()[2] for line in capsys.readouterr().out.splitlines()] == [
        f"{n}/5" for n in range(6)
    ]


def test_memory_reserves_host_and_cgroup_headroom(tmp_path, monkeypatch):
    from chipcompiler.engine import memory as memory_probe

    def mapped_path(value):
        return tmp_path / value.lstrip("/")

    files = {
        "/proc/meminfo": "MemTotal: 33554432 kB\nMemAvailable: 16777216 kB\n",
        "/proc/self/cgroup": "0::/test/child\n",
        "/sys/fs/cgroup/test/memory.max": str(4096 * 1024**2),
        "/sys/fs/cgroup/test/memory.current": str(2048 * 1024**2),
    }
    for name, content in files.items():
        path = mapped_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    monkeypatch.setattr(memory_probe, "Path", mapped_path)
    assert corner_runner.memory_headroom_mb() == 1024
    mapped_path("/proc/self/cgroup").write_text("5:memory:/test\n")
    assert corner_runner.memory_headroom_mb() == 0
    mapped_path("/proc/meminfo").unlink()
    assert corner_runner.memory_headroom_mb() == 0


def _failed_worker(_db, _snapshot, _job, log_path):
    if Path(log_path).stem == "0":
        raise SystemExit(7)
    time.sleep(30)


def test_worker_crash_reaps_remaining_processes(tmp_path, monkeypatch):
    original_children = {child.pid for child in multiprocessing.active_children()}
    tasks = [(None, None, None, tmp_path / f"{index}.log") for index in range(4)]
    with pytest.raises(RuntimeError, match="exited with 7"):
        corner_runner.run_corner_processes(_failed_worker, tasks, 2, lambda: None)
    assert {child.pid for child in multiprocessing.active_children()} == original_children


def test_runtime_observer_cancellation_is_checked():
    def cancel():
        raise RuntimeError("cancelled")

    observer = SimpleNamespace(raise_if_cancelled=cancel)
    workspace: Any = SimpleNamespace(_runtime_flow_observer=observer)
    with pytest.raises(RuntimeError, match="cancelled"):
        corner_runner.check_cancelled(workspace)


def test_spawn_cancellation_reaps_all_workers(tmp_path, monkeypatch):
    original_children = {child.pid for child in multiprocessing.active_children()}
    # Test cancellation independently of host memory; throttling has its own test.
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: 2048)
    monkeypatch.setattr(corner_runner, "get_process_rss_mb", lambda _: 0)
    tasks = [(None, None, None, tmp_path / f"{index}.log") for index in range(4)]
    started = time.monotonic()

    def cancel():
        if len(list(tmp_path.glob("*.log"))) == 2:
            raise RuntimeError("cancelled")
        assert time.monotonic() - started < 20

    with pytest.raises(RuntimeError, match="cancelled"):
        corner_runner.run_corner_processes(_slow_worker, tasks, 2, cancel)
    assert len(list(tmp_path.glob("*.log"))) == 2
    assert {child.pid for child in multiprocessing.active_children()} == original_children


def test_memory_counts_simultaneous_descendant_rss_once(tmp_path, monkeypatch):
    for pid, children in ((1, "2 3"), (2, "3"), (3, "")):
        path = tmp_path / str(pid) / "task" / str(pid) / "children"
        path.parent.mkdir(parents=True)
        path.write_text(children)
    monkeypatch.setattr(sta, "Path", lambda value: tmp_path / value.removeprefix("/proc/"))
    monkeypatch.setattr(sta, "get_process_rss_mb", lambda pid: {1: 10, 2: 20, 3: 30}[pid])
    peak = [0]
    sta.track_sta_process_memory(1, SimpleNamespace(wait=lambda _: True), peak)
    assert peak == [60]


def test_corner_worker_events_bracket_native_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "100")
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "0")
    ticks = iter([110, 120, 130, 500])
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(ticks))
    monkeypatch.setattr(corner_runner, "arm_parent_death_signal", lambda: None)
    monkeypatch.setattr(corner_runner, "redirect_stdio_to_file", lambda *_: None)

    def init(*_):
        assert os.environ["ECC_REPLAY_OFFSET_NS"] == "10"

    def timing(**_):
        assert os.environ["ECC_REPLAY_OFFSET_NS"] == "30"

    module = SimpleNamespace(
        install_crash_handler=lambda *_: True,
        init_config=init,
        load_data=lambda *_: True,
        run_timing=timing,
        close=lambda: None,
    )
    monkeypatch.setattr(corner_runner, "ECCToolsModule", lambda: module)
    monkeypatch.setattr("chipcompiler.tools.ecc.eccdb_module.database_type", lambda: Mock())
    context = {"corner": "slow", "temperature_c": 125, "rc_corner": "worst"}
    sta._run_corner({}, None, {"work_dir": "", "feature_dir": "", "replay_context": context}, "")
    events = sorted(
        (json.loads(p.read_text()) for p in tmp_path.glob("*.json")),
        key=lambda event: event["elapsed_ns"],
    )
    assert [(e["phase"], e["elapsed_ns"], e["metrics"]) for e in events] == [
        ("corner_started", 20, context),
        ("corner_completed", 400, context),
    ]


def test_sta_rejects_standalone_technology_archive(tmp_path):
    path = tmp_path / "technology.edb"
    database_type().create_empty().write_binary(path, domain="tech")
    with pytest.raises(ValueError, match="requires a self-contained Binary v3 bundle"):
        sta._validate_sta_bundle(path)


@pytest.mark.parametrize(("kind", "field_offset"), [(0x5, 4), (0x1001, 4), (0x9, 6), (0xB, 6)])
def test_sta_rejects_missing_or_wrong_schema_in_required_chunks(tmp_path, kind, field_offset):
    path = tmp_path / "design.edb"
    database_type().create_empty().write_binary(path)
    data = bytearray(path.read_bytes())
    toc_offset, count = struct.unpack_from("<QI", data, 48)
    for offset in range(toc_offset, toc_offset + count * 40, 40):
        if struct.unpack_from("<I", data, offset)[0] == kind:
            struct.pack_into("<H", data, offset + field_offset, 0)
            break
    else:
        pytest.fail(f"Native bundle did not contain chunk {kind:#x}")
    path.write_bytes(data)
    with pytest.raises(ValueError, match=f"missing or invalid chunk {kind:#x}"):
        sta._validate_sta_bundle(path)


def test_v3_corner_opens_netlist_only_and_publishes(tmp_path, monkeypatch):
    path = tmp_path / "design.edb"
    worker_db = Mock()
    opener = Mock(return_value=worker_db)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.eccdb_module.database_type",
        lambda: SimpleNamespace(open_binary=opener),
    )
    monkeypatch.setattr(corner_runner, "arm_parent_death_signal", lambda: None)
    monkeypatch.setattr(corner_runner, "redirect_stdio_to_file", lambda _path: None)
    publisher = Mock()
    monkeypatch.setattr("chipcompiler.tools.ecc.native_steps.publish_sta_artifacts", publisher)
    monkeypatch.delenv("ECC_THREADS", raising=False)
    job = {
        "config": tmp_path / "sta.json",
        "work_dir": tmp_path / "work",
        "report_dir": tmp_path / "report",
        "feature_dir": tmp_path / "feature",
        "lib_paths": [tmp_path / "max.lib"],
        "min_lib_paths": [tmp_path / "min.lib"],
        "sdc_path": tmp_path / "top.sdc",
        "spef_path": tmp_path / "top.spef",
        "output_modes": ("report", "structured"),
        "max_paths_per_analysis": 10,
        "max_paths": 100,
        "corner": "typical",
    }
    sta._run_corner("", path, dict(job, replay_context={}), tmp_path / "log")
    opener.assert_called_once_with(path, load_mask="netlist_only")
    worker_db.run_sta.assert_called_once_with(
        job["config"],
        {
            "output_sdf": 1,
            "liberty_files": [str(job["lib_paths"][0]), str(job["min_lib_paths"][0])],
            "min_lib_paths": [os.fspath(job["min_lib_paths"][0])],
            "sdc_file": os.fspath(job["sdc_path"]),
            "spef_file": os.fspath(job["spef_path"]),
            "temp_directory_path": os.fspath(job["work_dir"]),
            "output_timing_reports": 1,
            "output_timing_features": 1,
            "timing_path_limit": 10,
            "max_paths": 100,
            "timing_corner": "typical",
        },
    )
    publisher.assert_called_once_with(
        job["work_dir"], job["report_dir"], job["feature_dir"], job["output_modes"], output_sdf=True
    )
