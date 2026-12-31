import ctypes
import json
import multiprocessing
import os
import sys
import time
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.runtime.protocol.termination import child_termination_collector
from chipcompiler.tools.ecc import corner_runner
from chipcompiler.tools.ecc.corner_supervisor import Corner, make_invocation
from chipcompiler.tools.ecc.design_input import DesignInputSpec
from test.tools.ecc.sta_requests import sta_config


@dataclass(frozen=True)
class _Task:
    label: str
    work_dir: Path
    feature_dir: Path
    log_path: Path
    liberty_key: tuple[str, ...]

    @property
    def supervision(self) -> Corner:
        return Corner("sta", self.label)


def _jobs(root, keys):
    return [
        _Task(str(i), root / f"work{i}", root / f"feature{i}", root / f"{i}.log", (key,))
        for i, key in enumerate(keys)
    ]


_SPEC = DesignInputSpec("db", "tech", ("lef",), "test.def", None, "top")


class _Native:
    def install_crash_handler(self, path, disable_core):
        return not path and disable_core

    def init_config(self, *, db_config, output_dir, feature_dir):
        assert db_config == "db"
        self.paths = (output_dir, feature_dir)
        self.count = 0
        print("bootstrap", output_dir.name)

    def init_techlef(self, tech):
        assert tech == "tech"

    def init_lefs(self, lefs):
        assert lefs == ["lef"]

    def read_def(self, path):
        return path == "test.def"

    def update_step_paths(self, *, output_dir, feature_dir):
        self.paths = (output_dir, feature_dir)
        print("update", output_dir.name)

    def close(self):
        root = self.paths[0].parent
        (root / f"{os.getpid()}.closed").write_text(str(self.count))


def _spawn_worker(*args):
    with patch.object(corner_runner, "ECCToolsModule", _Native):
        corner_runner._corner_pool_worker(*args)


@pytest.fixture
def pool(monkeypatch):
    if sys.platform != "linux":
        pytest.skip("Corner processes require Linux parent-death signals")
    children = {child.pid for child in multiprocessing.active_children()}
    monkeypatch.setattr(corner_runner, "_corner_pool_worker", _spawn_worker)
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: 100000)
    monkeypatch.setattr(corner_runner, "get_process_rss_mb", lambda _: 0)
    yield corner_runner.run_corner_pool
    assert {child.pid for child in multiprocessing.active_children()} == children


def _record(module, job):
    assert module.paths == (job.work_dir, job.feature_dir)
    module.count += 1
    print(f"python:{job.label}", end="")
    ctypes.CDLL(None).printf(f"native:{job.label}".encode())
    return job.label, os.getpid(), module.count


def test_reuse_affinity_result_order_and_per_corner_capture(tmp_path, pool):
    jobs = _jobs(tmp_path, "ABAA")
    results = pool(_SPEC, _record, jobs, 1, lambda: None)
    pid = results[0][1]
    assert results == [("0", pid, 1), ("1", pid, 4), ("2", pid, 2), ("3", pid, 3)]
    assert (tmp_path / f"{pid}.closed").read_text() == "4"
    for i, job in enumerate(jobs):
        action = "bootstrap" if not i else "update"
        assert job.log_path.read_text() == f"{action} work{i}\npython:{i}native:{i}"


def _logging_worker(_module, job):
    print("loading\npropagating clocks\n  ", flush=True)
    deadline = time.monotonic() + 15
    while not job.work_dir.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_worker_heartbeat_samples_fresh_output_then_elapsed_time(tmp_path, pool, capsys):
    jobs = _jobs(tmp_path, "AA")
    for job in jobs:
        job.log_path.write_text("old result\n")
    lines = []

    def check():
        lines.extend(capsys.readouterr().out.splitlines())
        for job in jobs:
            sample = f"active: {job.label}; propagating clocks)"
            if any(sample in line for line in lines[:-1]):
                job.work_dir.touch()

    pool(_SPEC, _logging_worker, jobs, 1, check, heartbeat_interval=0.01)
    assert lines[0] == "[progress] corners 0/2 completed (active: 0)"
    for index, job in enumerate(jobs):
        assert "old result" not in job.log_path.read_text()
        prefix = f"[progress] corners {index}/2 completed (active: {job.label}"
        sample = f"{prefix}; propagating clocks)"
        assert lines.count(sample) == 1
        assert lines[lines.index(sample) + 1].startswith(f"{prefix} ")
    assert lines[-1].startswith("[progress] corners 2/2 completed (latest: 1 ")


@pytest.mark.parametrize(
    ("preferred", "active", "expected"),
    [("B", "", 1), (None, "", 2), (None, "C", 0), (None, "ABC", 2)],
)
def test_scheduler_prefers_warm_then_largest_unowned_then_largest_active(
    tmp_path, preferred, active, expected
):
    jobs = _jobs(tmp_path, "ABCCAC")
    pending = list(enumerate(jobs))
    assert corner_runner._pop_next_job(
        pending,
        preferred_liberty=(preferred,) if preferred else None,
        active_liberties={(key,) for key in active},
    ) == (expected, jobs[expected])
    assert [job for _, job in pending] == jobs[:expected] + jobs[expected + 1 :]


def _steal(module, job):
    marker = job.log_path.parent / "stolen"
    if job.label == "0":
        deadline = time.monotonic() + 10
        while not marker.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
    elif job.liberty_key == ("A",):
        marker.touch()
    return _record(module, job)


def test_spawn_claims_unowned_group_then_steals_from_busy_worker(tmp_path, pool):
    jobs = _jobs(tmp_path, "AAABB")
    results = pool(_SPEC, _steal, jobs, 2, lambda: None)
    assert results[0][1] != results[3][1]
    assert results[3][2] == 1
    assert results[4][1:] == (results[3][1], 2)
    assert results[1][1:] == (results[3][1], 3)


def test_liberty_memory_uses_largest_corner_and_counts_each_path_once(tmp_path):
    first, second = tmp_path / "first.lib", tmp_path / "second.lib"
    first.write_bytes(b"a" * 1024)
    second.write_bytes(b"b" * 512)
    large, small = _jobs(tmp_path, [str(first), str(second)])
    paths = (str(first), str(tmp_path / "missing.lib"), str(second), str(first))
    jobs = [replace(large, liberty_key=paths), small]
    assert corner_runner._liberty_memory_mb(jobs) == 1536 / 1024**2 * 18.0


def _worker_budget(_module, _job):
    return os.getpid(), corner_runner.thread_budget()


@pytest.mark.parametrize(
    "headroom, workers, initial_memory_mb, expected_workers, expected_threads",
    [(12400, 4, 0, 2, 2), (12400, 4, 2200, 1, 4), (55000, 5, 0, 5, 1), (55000, 10, 0, 5, 2)],
)
def test_liberty_memory_limits_workers_and_redistributes_threads(
    tmp_path,
    pool,
    monkeypatch,
    headroom,
    workers,
    initial_memory_mb,
    expected_workers,
    expected_threads,
):
    library = tmp_path / "corner.lib"
    with library.open("wb") as stream:
        stream.truncate(int(232.4 * 1024**2))
    jobs = _jobs(tmp_path, [str(library)] * 5)
    monkeypatch.setenv(corner_runner.ENV_THREADS, str(workers))
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: headroom)

    results = pool(
        _SPEC, _worker_budget, jobs, workers, lambda: None, initial_memory_mb=initial_memory_mb
    )

    assert len({pid for pid, _ in results}) == expected_workers
    assert {threads for _, threads in results} == {expected_threads}


@pytest.mark.parametrize("workers, keys", [(1, "AA"), (4, "A")])
def test_serial_pool_skips_headroom_probe(tmp_path, pool, monkeypatch, workers, keys):
    monkeypatch.setenv(corner_runner.ENV_THREADS, "4")
    with patch.object(corner_runner, "memory_headroom_mb", return_value=100000) as probe:
        results = pool(_SPEC, _worker_budget, _jobs(tmp_path, keys), workers, lambda: None)
    probe.assert_not_called()
    assert {threads for _, threads in results} == {4}


@pytest.mark.parametrize(
    "initial_headroom, live_headroom, expected_workers, expected_threads",
    [
        (0, 0, 1, 6),
        (1024, 100000, 1, 6),
        (2048, 100000, 2, 3),
        (100000, 2048, 2, 2),
        (100000, 100000, 3, 2),
    ],
)
def test_memory_headroom_limits_dispatch(
    tmp_path,
    monkeypatch,
    initial_headroom,
    live_headroom,
    expected_workers,
    expected_threads,
    pool,
    capsys,
):
    readings = iter([initial_headroom])
    monkeypatch.setattr(corner_runner, "memory_headroom_mb", lambda: next(readings, live_headroom))
    monkeypatch.setenv(corner_runner.ENV_THREADS, "6")
    maximum = 0

    def check():
        nonlocal maximum
        maximum = max(maximum, len(multiprocessing.active_children()))

    results = pool(_SPEC, _worker_budget, _jobs(tmp_path, "AAAAA"), 3, check)
    assert maximum == expected_workers
    assert {threads for _, threads in results} == {expected_threads}
    assert len(list(tmp_path.glob("*.log"))) == 5
    assert [line.split()[2] for line in capsys.readouterr().out.splitlines()] == [
        f"{n}/5" for n in range(6)
    ]


def test_memory_reserves_host_and_cgroup_headroom(tmp_path, monkeypatch):
    from chipcompiler.runtime.supervisor import memory as memory_probe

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


def _crash(module, job, *, fail_at):
    if job.liberty_key == ("B",):
        time.sleep(30)
    if module.count == fail_at:
        os._exit(7)
    return _record(module, job)


@pytest.mark.parametrize("fail_at", [0, 1])
def test_worker_crash_reaps_remaining_processes(tmp_path, pool, fail_at):
    with pytest.raises(StepDiagnosticError, match=rf"exited with 7.*{fail_at}\.log"):
        pool(_SPEC, partial(_crash, fail_at=fail_at), _jobs(tmp_path, "AAB"), 2, lambda: None)


def test_bootstrap_failure_is_captured_and_module_closed(tmp_path, pool):
    spec = DesignInputSpec("db", "tech", ("lef",), "invalid.def", None, "top")
    jobs = _jobs(tmp_path, "A")
    with pytest.raises(StepDiagnosticError, match=r"0\.log"):
        pool(spec, _record, jobs, 1, lambda: None)
    assert "ECC failed to read DEF input: invalid.def" in jobs[0].log_path.read_text()
    assert [path.read_text() for path in tmp_path.glob("*.closed")] == ["0"]


def _exception(module, job):
    if module.count:
        raise ValueError("second job failed")
    return _record(module, job)


def test_traceback_retained_in_failing_log(tmp_path, pool):
    jobs = _jobs(tmp_path, "AA")
    with pytest.raises(StepDiagnosticError, match=r"1\.log"):
        pool(_SPEC, _exception, jobs, 1, lambda: None)
    assert "Traceback" not in jobs[0].log_path.read_text()
    assert "ValueError: second job failed" in jobs[1].log_path.read_text()


def test_sta_config_prefers_workspace_and_defaults_for_legacy_files(tmp_path, monkeypatch):
    monkeypatch.setattr(corner_runner, "env_thread_budget", lambda: 12)
    shared = tmp_path / "shared.json"
    workspace = SimpleNamespace(directory=tmp_path, config={"sta": shared})
    assert corner_runner.sta_output_sdf(workspace)
    shared.write_text(json.dumps(sta_config(max_parallel_corners=2, output_sdf=False)))
    assert not corner_runner.sta_output_sdf(workspace)
    assert corner_runner.corner_workers(workspace) == 2
    local = tmp_path / "config" / "sta_ecc.json"
    local.parent.mkdir()
    legacy = sta_config()
    del legacy["max_parallel_corners"], legacy["output_sdf"]
    local.write_text(json.dumps(legacy))
    assert corner_runner.sta_output_sdf(workspace)
    assert corner_runner.corner_workers(workspace) == 5
    local.write_text(json.dumps({"output_sdf": 1}))
    with pytest.raises(ValueError, match="output_sdf must be a boolean"):
        corner_runner.sta_output_sdf(workspace)


def test_serial_progress_only_advances_after_success(tmp_path, capsys):
    jobs = _jobs(tmp_path, "AB")
    checks = []
    for job in corner_runner.serial_corners(jobs, lambda: checks.append(True)):
        if job == jobs[1]:
            break
    assert len(checks) == 2
    assert [line.split()[2] for line in capsys.readouterr().out.splitlines()] == [
        "0/2",
        "1/2",
        "1/2",
    ]


def test_runtime_observer_cancellation_is_checked():
    def cancel():
        raise RuntimeError("cancelled")

    observer = SimpleNamespace(raise_if_cancelled=cancel)
    workspace: Any = SimpleNamespace(_runtime_flow_observer=observer)
    with pytest.raises(RuntimeError, match="cancelled"):
        corner_runner.check_cancelled(workspace)


def _slow_worker(module, job, *, stop_at):
    if module.count == stop_at:
        job.work_dir.mkdir()
        time.sleep(30)
    return _record(module, job)


@pytest.mark.parametrize("stop_at", [0, 1])
def test_spawn_cancellation_reaps_all_workers(tmp_path, pool, stop_at):
    started = time.monotonic()

    def cancel():
        if len(list(tmp_path.glob("work*"))) == 2:
            raise RuntimeError("cancelled")
        assert time.monotonic() - started < 20

    with child_termination_collector() as records, pytest.raises(RuntimeError, match="cancelled"):
        pool(_SPEC, partial(_slow_worker, stop_at=stop_at), _jobs(tmp_path, "AAABBB"), 2, cancel)
    assert len(records) == len(list(tmp_path.glob("*.log"))) == 2 * (stop_at + 1)
    assert sum(record["sibling_cancelled"] for record in records) == 2


def test_corner_worker_anchors_native_capture_per_job(tmp_path, monkeypatch):
    for key in ("ECOS_ATTEMPT_ID", "ECOS_INVOCATION_ID", "ECOS_PASS_ID"):
        monkeypatch.setenv(key, "parent")
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "100")
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "0")
    ticks = iter([110, 130])
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(ticks))
    monkeypatch.setattr(corner_runner, "arm_parent_death_signal", lambda: None)

    class Module(_Native):
        def init_config(self, **kwargs):
            assert os.environ["ECC_REPLAY_OFFSET_NS"] == "10"
            super().init_config(**kwargs)

    monkeypatch.setattr(corner_runner, "ECCToolsModule", Module)
    first, second = _jobs(tmp_path, "AB")
    first_inv = make_invocation(first.supervision, 0, first.log_path, tmp_path)
    second_inv = make_invocation(second.supervision, 1, second.log_path, tmp_path)
    parent, child = multiprocessing.Pipe()
    with parent:
        parent.send((second, second_inv))
        parent.send(None)
        corner_runner._corner_pool_worker(
            _SPEC, lambda *_: os.environ["ECC_REPLAY_OFFSET_NS"], first, first_inv, child, None
        )
        assert [parent.recv() for _ in range(3)] == [
            ("done", "10"),
            ("done", "30"),
            ("closed", None),
        ]
