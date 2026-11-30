import json
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.data.pdk import PDK
from chipcompiler.data.workspace.tool_configs import tool_config
from chipcompiler.tools.ecc import sta_parallel as sta

_STA_CONFIGS_DIR = Path(__file__).resolve().parents[3] / "chipcompiler/tools/ecc/configs"


def _default_sta_config():
    return tool_config(_STA_CONFIGS_DIR, "sta_ecc.json", PDK(name="ics55", version="v1"))


def _guarded_worker(connection, stale_parent):
    import ctypes

    if stale_parent:
        sta.multiprocessing.parent_process = lambda: SimpleNamespace(pid=-1)
    sta._arm_parent_death_signal()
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
    sta._arm_parent_death_signal()
    connection.send(os.getpid())
    time.sleep(30)


def _guarded_parent(connection):
    sta._arm_parent_death_signal()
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
    return SimpleNamespace(
        directory=tmp_path / ".agent" / "candidates" / "one", config={"db": "db.json"}
    )


def _sta_config(**overrides):
    return {**_default_sta_config(), **overrides}


def test_worker_setting_applies_to_every_workspace_sta_step(tmp_path, monkeypatch):
    monkeypatch.setattr(sta.sys, "platform", "linux")
    monkeypatch.setattr(sta.os, "cpu_count", lambda: 32)
    monkeypatch.setattr(sta.os, "sched_getaffinity", lambda _: set(range(32)), raising=False)
    workspace = _workspace(tmp_path)
    config_path = tmp_path / "sta.json"
    workspace.config["sta"] = config_path
    config_path.write_text("{}")
    step: Any = SimpleNamespace(tool="ecc", name="sta")
    assert sta.sta_workers(workspace, step) == 1
    monkeypatch.setenv("ECOS_AGENT_STA_WORKERS", "4")
    for value in (1, 2, 3, 4, 13):
        config = _sta_config(max_parallel_corners=value)
        config_path.write_text(json.dumps(config))
        corner_count = sum(len(rcs) for group in config["signoff"] for rcs in group.values())
        assert sta.sta_workers(workspace, step) == min(value, corner_count)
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
    config_path.write_text(json.dumps(_sta_config(max_parallel_corners=32, signoff=signoff)))
    monkeypatch.setattr(sta.sys, "platform", "linux")
    monkeypatch.setattr(sta.os, "cpu_count", lambda: cpu_count)
    monkeypatch.setattr(sta.os, "sched_getaffinity", lambda _: set(range(32)), raising=False)
    workspace = SimpleNamespace(config={"sta": config_path})
    step = SimpleNamespace(tool="ecc", name="sta")
    assert sta.sta_workers(workspace, step) == expected


def test_non_linux_keeps_serial_default(tmp_path, monkeypatch):
    monkeypatch.setattr(sta.sys, "platform", "darwin")
    workspace = _workspace(tmp_path)
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(_sta_config(max_parallel_corners=13)))
    workspace.config["sta"] = config_path
    step: Any = SimpleNamespace(tool="ecc", name="sta")
    assert sta.sta_workers(workspace, step) == 1


@pytest.mark.skipif(not hasattr(os, "sched_getaffinity"), reason="CPU affinity unavailable")
def test_cpu_affinity_limits_corner_concurrency(tmp_path, monkeypatch):
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(_sta_config(max_parallel_corners=13)))
    workspace: Any = SimpleNamespace(config={"sta": config_path})
    monkeypatch.setattr(sta.sys, "platform", "linux")
    monkeypatch.setattr(sta.os, "sched_getaffinity", lambda _: {0})
    assert sta.sta_workers(workspace, SimpleNamespace(tool="ecc", name="sta")) == 1


def test_env_threads_caps_sta_worker_count(tmp_path, monkeypatch):
    config_path = tmp_path / "sta.json"
    config_path.write_text(json.dumps(_sta_config(max_parallel_corners=13)))
    workspace: Any = SimpleNamespace(config={"sta": config_path})
    monkeypatch.setattr(sta.sys, "platform", "linux")
    monkeypatch.setenv("ECC_THREADS", "2")
    assert sta.sta_workers(workspace, SimpleNamespace(tool="ecc", name="sta")) == 2


@pytest.mark.parametrize("workers", [1, 2, 3, 4, 13])
def test_cli_tool_dispatch_uses_the_sta_config(tmp_path, monkeypatch, workers):
    config_path = tmp_path / "sta.json"
    config = _sta_config(max_parallel_corners=workers)
    config_path.write_text(json.dumps(config))
    workspace: Any = SimpleNamespace(config={"sta": config_path})
    step: Any = SimpleNamespace(name="sta", tool="ecc")
    monkeypatch.setattr(sta.sys, "platform", "linux")
    monkeypatch.setattr(sta.os, "cpu_count", lambda: 32)
    monkeypatch.setattr(sta.os, "sched_getaffinity", lambda _: set(range(32)), raising=False)
    monkeypatch.setattr(sta.runner, "is_eda_exist", lambda: True)
    calls = []
    monkeypatch.setattr(sta.runner, "run_sta", lambda **_: calls.append(1) or True)
    monkeypatch.setattr(sta, "run_parallel_sta", lambda *args: calls.append(args[-1]) or True)
    assert sta.runner.run_step(workspace, step) is True
    corner_count = sum(len(rcs) for group in config["signoff"] for rcs in group.values())
    assert calls == [min(workers, corner_count)]


@pytest.mark.parametrize("fail", [False, True])
def test_full_corner_barrier_isolates_jobs_and_publishes_only_after_success(
    tmp_path, monkeypatch, fail
):
    workspace = _workspace(tmp_path)
    step: Any = SimpleNamespace(log=SimpleNamespace(dir=tmp_path / "log"))
    module = SimpleNamespace(save_data=lambda _: None, is_db_data_exists=lambda _: True)
    proxy = sta._ParallelTiming(module, workspace, step, 2, 13, tmp_path / "temporary")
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

    def run(jobs, workers, check):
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

    monkeypatch.setattr(sta, "_run_processes", run)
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


def test_failed_validation_clears_stale_corner_and_aggregate(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    step: Any = SimpleNamespace(
        report=SimpleNamespace(dir=tmp_path / "report"),
        feature=SimpleNamespace(dir=tmp_path / "feature"),
        analysis=SimpleNamespace(dir=tmp_path / "analysis"),
        data=SimpleNamespace(dir=tmp_path),
    )
    item = dict(corner="MAX", temperature=125, rcx_corner="rcworst")
    for root in (step.report.dir, step.feature.dir):
        directory = sta.sta_artifact_directory(root, "MAX", 125, "rcworst")
        assert directory is not None
        directory.mkdir(parents=True)
        (directory / "qor_summary.json").write_text("old")
    step.analysis.dir.mkdir()
    (step.analysis.dir / "qor_metrics.json").write_text("old")
    monkeypatch.setattr(sta.runner, "collect_sta_signoff_items", lambda *_: [item])
    monkeypatch.setattr(sta.runner, "get_eda_instance", lambda *_: object())
    monkeypatch.setattr(sta.runner, "run_prepared_sta", lambda *_: False)
    assert sta.run_parallel_sta(workspace, step, None, 2) is False
    assert not list(tmp_path.rglob("*.json"))
    assert not list(tmp_path.glob("agent-sta-*"))


def _slow_worker(_db, _snapshot, _job, log_path):
    Path(log_path).write_text("started")
    time.sleep(30)


def _short_worker(_db, _snapshot, _job, log_path):
    Path(log_path).write_text("started")
    time.sleep(0.1)


@pytest.mark.parametrize("headroom, expected", [(0, 1), (2048, 2), (100000, 3)])
def test_memory_headroom_limits_dispatch(tmp_path, monkeypatch, headroom, expected):
    monkeypatch.setattr(sta, "_run_corner", _short_worker)
    monkeypatch.setattr(sta, "_memory_headroom_mb", lambda: headroom)
    monkeypatch.setattr(sta, "get_process_rss_mb", lambda _: 0)
    maximum = 0

    def check():
        nonlocal maximum
        maximum = max(maximum, len(multiprocessing.active_children()))

    tasks = [(None, None, None, tmp_path / f"{index}.log") for index in range(5)]
    sta._run_processes(tasks, 3, check)
    assert maximum == expected
    assert len(list(tmp_path.glob("*.log"))) == 5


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
    assert sta._memory_headroom_mb() == 1024
    mapped_path("/proc/self/cgroup").write_text("5:memory:/test\n")
    assert sta._memory_headroom_mb() == 0
    mapped_path("/proc/meminfo").unlink()
    assert sta._memory_headroom_mb() == 0


def _failed_worker(_db, _snapshot, _job, log_path):
    if Path(log_path).stem == "0":
        raise SystemExit(7)
    time.sleep(30)


def test_worker_crash_reaps_remaining_processes(tmp_path, monkeypatch):
    original_children = {child.pid for child in multiprocessing.active_children()}
    monkeypatch.setattr(sta, "_run_corner", _failed_worker)
    tasks = [(None, None, None, tmp_path / f"{index}.log") for index in range(4)]
    with pytest.raises(RuntimeError, match="exited with 7"):
        sta._run_processes(tasks, 2, lambda: None)
    assert {child.pid for child in multiprocessing.active_children()} == original_children


def test_runtime_observer_cancellation_is_checked():
    def cancel():
        raise RuntimeError("cancelled")

    observer = SimpleNamespace(raise_if_cancelled=cancel)
    workspace: Any = SimpleNamespace(_runtime_flow_observer=observer)
    with pytest.raises(RuntimeError, match="cancelled"):
        sta._check_cancelled(workspace)


def test_spawn_cancellation_reaps_all_workers(tmp_path, monkeypatch):
    original_children = {child.pid for child in multiprocessing.active_children()}
    monkeypatch.setattr(sta, "_run_corner", _slow_worker)
    # Test cancellation independently of host memory; throttling has its own test.
    monkeypatch.setattr(sta, "_memory_headroom_mb", lambda: 2048)
    monkeypatch.setattr(sta, "get_process_rss_mb", lambda _: 0)
    tasks = [(None, None, None, tmp_path / f"{index}.log") for index in range(4)]
    started = time.monotonic()

    def cancel():
        if len(list(tmp_path.glob("*.log"))) == 2:
            raise RuntimeError("cancelled")
        assert time.monotonic() - started < 20

    with pytest.raises(RuntimeError, match="cancelled"):
        sta._run_processes(tasks, 2, cancel)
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
    monkeypatch.setattr(sta, "_arm_parent_death_signal", lambda: None)
    monkeypatch.setattr(sta, "redirect_stdio_to_file", lambda *_: None)

    def init(*_):
        assert os.environ["ECC_REPLAY_OFFSET_NS"] == "10"

    def timing(**_):
        assert os.environ["ECC_REPLAY_OFFSET_NS"] == "30"

    module = SimpleNamespace(
        init_config=init, load_data=lambda *_: True, run_timing=timing, close=lambda: None
    )
    monkeypatch.setattr(sta, "ECCToolsModule", lambda: module)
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


def _write_v3_bundle(path, *, chunks=None, magic=b"ECCDB\x03\x00\x00"):
    if chunks is None:
        chunks = sorted(sta._STA_BUNDLE_CHUNKS)
    payload = bytearray()
    entries = bytearray()
    for kind in chunks:
        offset = sta._BINARY_V3_HEADER.size + len(payload)
        payload.extend(b"\x01" * 8)
        entries.extend(sta._BINARY_V3_CHUNK.pack(kind, 1, 0, 0, 0, 0, 0, offset, 8, 8))
    toc = sta._BINARY_V3_HEADER.size + len(payload)
    header = sta._BINARY_V3_HEADER.pack(magic, 3, 0, 4, 0, 0, 0, 0, 0, toc, len(chunks), 0)
    checksum = sta.crc32(header[:-4]).to_bytes(4, "little")
    path.write_bytes(header[:-4] + checksum + payload + entries)


@pytest.mark.parametrize("relative", ["design.edb", "eccdb_bundle", "eccdb_bundle/design.edb"])
def test_v3_snapshot_skips_legacy_validation(tmp_path, monkeypatch, relative):
    output = tmp_path / "snapshot" / relative

    def save(snapshot):
        assert snapshot == tmp_path / "snapshot"
        output.parent.mkdir(parents=True)
        _write_v3_bundle(output)

    def legacy_validation(_path):
        pytest.fail("Binary v3 snapshot invoked the legacy iDB validator")

    module = SimpleNamespace(save_data=save, is_db_data_exists=legacy_validation)
    step: Any = SimpleNamespace(log=SimpleNamespace(dir=tmp_path / "log"))
    timing = sta._ParallelTiming(module, _workspace(tmp_path), step, 2, 1, tmp_path)
    snapshots = []
    monkeypatch.setattr(
        sta, "_run_processes", lambda jobs, *_: snapshots.extend(job[1] for job in jobs)
    )
    timing.run_timing(report_dir=tmp_path / "report", feature_dir=tmp_path / "feature")
    assert snapshots == [output]


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"magic": b"legacy!!"}, "Invalid STA Binary v3 header"),
        ({"chunks": [1, 5, 6, 8, 0x1001]}, "missing required chunks"),
    ],
)
def test_v3_snapshot_rejects_invalid_header_or_missing_netlist(tmp_path, changes, error):
    path = tmp_path / "design.edb"
    _write_v3_bundle(path, **changes)
    with pytest.raises(ValueError, match=error):
        sta._validate_sta_bundle(path)


def test_v3_corner_opens_netlist_only_and_publishes(tmp_path, monkeypatch):
    from unittest.mock import Mock

    path = tmp_path / "design.edb"
    _write_v3_bundle(path)
    worker_db = Mock()
    opener = Mock(return_value=worker_db)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.eccdb_module.database_type",
        lambda: SimpleNamespace(open_binary=opener),
    )
    monkeypatch.setattr(sta, "_arm_parent_death_signal", lambda: None)
    monkeypatch.setattr(sta, "redirect_stdio_to_file", lambda _path: None)
    publisher = Mock()
    monkeypatch.setattr(sta, "publish_sta_artifacts", publisher)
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
    sta._run_corner("unused", path, job, tmp_path / "log")
    opener.assert_called_once_with(path, load_mask="netlist_only")
    worker_db.run_sta.assert_called_once_with(
        config=job["config"],
        options={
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
        job["work_dir"], job["report_dir"], job["feature_dir"], job["output_modes"]
    )


def test_legacy_corner_loads_idb_snapshot(tmp_path, monkeypatch):
    from unittest.mock import Mock

    module = Mock()
    monkeypatch.setattr(sta, "_arm_parent_death_signal", lambda: None)
    monkeypatch.setattr(sta, "redirect_stdio_to_file", lambda _path: None)
    monkeypatch.setattr(sta, "ECCToolsModule", lambda: module)
    snapshot = tmp_path / "snapshot"
    job = {"work_dir": tmp_path / "work", "feature_dir": tmp_path / "feature"}
    sta._run_corner("db.json", snapshot, job, tmp_path / "log")
    module.init_config.assert_called_once_with("db.json", job["work_dir"], job["feature_dir"])
    module.load_data.assert_called_once_with(snapshot)
    module.run_timing.assert_called_once_with(**job)
    module.close.assert_called_once_with()
