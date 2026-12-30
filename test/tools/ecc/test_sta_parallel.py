import json
import multiprocessing
import os
import signal
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import corner_runner, runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.design_input import DesignInputSpec
from chipcompiler.tools.ecc.eccdb_module import database_type
from chipcompiler.tools.ecc.execution import parallel as sta
from chipcompiler.tools.ecc.sta_artifacts import record_sta_published_corners
from test.tools.ecc.power_fakes import FakePowerModule, FakeSubFlow
from test.tools.ecc.sta_requests import signoff_step, sta_config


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
            "from chipcompiler.runtime.worker.signals import arm_parent_death_signal; "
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


def test_sta_output_sdf_defaults_for_missing_and_legacy_configs(tmp_path):
    workspace = _workspace(tmp_path)
    assert corner_runner.sta_output_sdf(workspace) is True
    workspace.config["sta"] = None
    assert corner_runner.sta_output_sdf(workspace) is True
    path = tmp_path / "sta.json"
    workspace.config["sta"] = path
    assert corner_runner.sta_output_sdf(workspace) is True
    path.write_text("{}")
    assert corner_runner.sta_output_sdf(workspace) is True


@pytest.mark.parametrize("value", [True, False])
def test_sta_output_sdf_reads_configured_boolean(tmp_path, value):
    path = tmp_path / "sta.json"
    path.write_text(json.dumps({"output_sdf": value}))
    assert corner_runner.sta_output_sdf(SimpleNamespace(config={"sta": path})) is value


@pytest.mark.parametrize("value", [0, 1, "false", None, [], {}])
def test_sta_output_sdf_rejects_non_booleans(tmp_path, value):
    path = tmp_path / "sta.json"
    path.write_text(json.dumps({"output_sdf": value}))
    with pytest.raises(ValueError, match="^STA output_sdf must be a boolean$"):
        corner_runner.sta_output_sdf(SimpleNamespace(config={"sta": path}))


def test_sta_output_sdf_propagates_malformed_json(tmp_path):
    path = tmp_path / "sta.json"
    path.write_text('{"output_sdf":')
    with pytest.raises(json.JSONDecodeError):
        corner_runner.sta_output_sdf(SimpleNamespace(config={"sta": path}))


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


@pytest.fixture
def sta_module():
    module = Mock()
    module.feature_sammry = FakePowerModule().feature_sammry
    return module


@pytest.mark.parametrize("fail", [False, True])
def test_full_corner_plan_stages_all_jobs_before_publishing(
    timing_workspace, sta_module, monkeypatch, fail
):
    workspace = timing_workspace
    config = workspace.config["sta"]
    config.write_text(json.dumps({**json.loads(config.read_text()), "output_sdf": False}))
    read_sdf = Mock(wraps=corner_runner.sta_output_sdf)
    monkeypatch.setattr(corner_runner, "sta_output_sdf", read_sdf)
    step: Any = signoff_step(workspace, StepEnum.STA)
    step.input.def_ = workspace.directory / "gcd.def"
    step.input.def_.touch()
    items = runner.collect_sta_signoff_items(workspace, step)
    items[0]["min_liberty_files"] = [str(step.input.def_)]
    collect = Mock(return_value=items)
    monkeypatch.setattr(runner, "collect_sta_signoff_items", collect)
    monkeypatch.setattr(runner, "get_eda_instance", lambda *_: sta_module)
    monkeypatch.setattr(runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "save_data", lambda **_: True)
    monkeypatch.setattr(runner, "run_analysis", lambda **_: None)
    destinations = []

    def run(spec, handler, jobs, workers, check, *, initial_memory_mb):
        assert initial_memory_mb == 0
        assert spec.def_path == str(step.input.def_)
        assert handler is sta.run_timing_corner
        assert workers == 2
        assert len({job.work_dir for job in jobs}) == len(items) == 13
        for job, item in zip(jobs, items, strict=True):
            assert job.liberty_key == tuple(item["liberty_files"] + item["min_liberty_files"])
            assert job.supervision == Corner(
                "sta", job.corner, item["rcx_corner"], str(item["temperature"])
            )
            assert job.spef_path == item["spef_file"]
            assert job.output_sdf is False
            assert job.sdc_path.is_file()
            for staged, root in (
                (job.report_dir, step.report.dir),
                (job.feature_dir, step.feature.dir),
            ):
                target = root / job.corner / "result.json"
                assert not target.exists()
                destinations.append((target, job.corner))
                (staged / "result.json").write_text(job.corner)
        if fail:
            raise RuntimeError("corner failed")
        check()

    monkeypatch.setattr(sta, "run_corner_pool", run)
    if fail:
        with pytest.raises(RuntimeError, match="corner failed"):
            runner.run_parallel_sta(workspace, step, None, 2)
        assert not any(target.exists() for target, _ in destinations)
    else:
        assert runner.run_parallel_sta(workspace, step, None, 2)
        assert all(target.read_text() == corner for target, corner in destinations)
    collect.assert_called_once_with(workspace, step)
    read_sdf.assert_called_once_with(workspace)
    assert not list(step.data.dir.glob("ecc-sta-*"))


@pytest.mark.parametrize("invalid", ["min_lib", "sdc", "scenario", "destination"])
def test_serial_plan_validates_last_item_before_first_execution(
    timing_workspace, sta_module, monkeypatch, invalid
):
    workspace = timing_workspace
    step = signoff_step(workspace, StepEnum.STA)
    items = runner.collect_sta_signoff_items(workspace, step)
    if invalid == "min_lib":
        items[-1]["min_liberty_files"] = [str(workspace.directory / "missing.lib")]
    elif invalid == "sdc":
        paths = [workspace.pdk.sdc] * (len(items) - 1) + [workspace.directory / "missing.tcl"]
        monkeypatch.setattr(sta, "step_tcl_path", Mock(side_effect=paths))
    elif invalid == "scenario":
        items.append({**items[-1], "temperature": 85})
    else:
        items.append({**items[-1], "rcx_corner": items[-1]["rcx_corner"] + " "})
    monkeypatch.setattr(runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(sta, "run_timing_corner", lambda *_: pytest.fail("invalid plan executed"))
    assert not runner.run_prepared_sta(workspace, step, sta_module, items)


def test_serial_sta_reports_each_corner_around_native_execution(
    timing_workspace, sta_module, monkeypatch, capsys
):
    workspace = timing_workspace
    step = signoff_step(workspace, StepEnum.STA)
    items = runner.collect_sta_signoff_items(workspace, step)[:2]
    first, second = sta.sta_signoff_item_corners(items)
    monkeypatch.setattr(sta, "run_timing_corner", lambda _, job: print(f"timing {job.label}"))
    monkeypatch.setattr(runner, "EccSubFlow", FakeSubFlow)
    monkeypatch.setattr(runner, "save_data", lambda **_: True)
    monkeypatch.setattr(runner, "run_analysis", lambda **_: None)
    ticks = iter([0.0, 1.0, 1.0, 3.0])
    monkeypatch.setattr(corner_runner, "time", SimpleNamespace(monotonic=ticks.__next__))
    capsys.readouterr()
    assert runner.run_prepared_sta(workspace, step, sta_module, items)
    assert capsys.readouterr().out.splitlines() == [
        f"[progress] corners 0/2 completed (active: {first})",
        f"timing {first}",
        f"[progress] corners 1/2 completed (latest: {first} 1.0s)",
        f"[progress] corners 1/2 completed (active: {second})",
        f"timing {second}",
        f"[progress] corners 2/2 completed (latest: {second} 2.0s)",
    ]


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


def test_memory_counts_simultaneous_descendant_rss_once(tmp_path, monkeypatch):
    for pid, children in ((1, "2 3"), (2, "3"), (3, "")):
        path = tmp_path / str(pid) / "task" / str(pid) / "children"
        path.parent.mkdir(parents=True)
        path.write_text(children)
    monkeypatch.setattr(
        corner_runner, "Path", lambda value: tmp_path / value.removeprefix("/proc/")
    )
    monkeypatch.setattr(corner_runner, "get_process_rss_mb", lambda pid: {1: 10, 2: 20, 3: 30}[pid])
    peak = [0]
    sta.track_sta_process_memory(1, SimpleNamespace(wait=lambda _: True), peak)
    assert peak == [60]


def test_corner_worker_events_bracket_native_execution(timing_workspace, sta_module, monkeypatch):
    workspace = timing_workspace
    step = signoff_step(workspace, StepEnum.STA)
    items = runner.collect_sta_signoff_items(workspace, step)[:1]
    [job] = sta.prepare_sta_jobs(workspace, step, items, str(workspace.config["sta"]))
    capture = workspace.directory / "capture"
    capture.mkdir()
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "100")
    monkeypatch.setenv("ECC_REPLAY_OFFSET_NS", "0")
    ticks = iter([120, 130, 500])
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(ticks))

    def timing(**_):
        assert os.environ["ECC_REPLAY_OFFSET_NS"] == "30"

    sta_module.run_timing.side_effect = timing
    context = {"corner": job.corner, "temperature_c": job.temperature, "rc_corner": job.rc}
    sta.run_timing_corner(sta_module, job)
    sta_module.run_timing.assert_called_once()
    events = sorted(
        (json.loads(p.read_text()) for p in capture.glob("*.json")),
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
    publisher = Mock()
    monkeypatch.setattr("chipcompiler.tools.ecc.native_steps.publish_sta_artifacts", publisher)
    monkeypatch.setattr(
        "chipcompiler.tools.ecc.native_steps.eccdb_capability", lambda name: name == "LIBERTY_CACHE"
    )
    monkeypatch.delenv("ECC_THREADS", raising=False)
    job = sta.StaCornerJob(
        config=str(tmp_path / "sta.json"),
        work_dir=tmp_path / "work",
        report_dir=tmp_path / "report",
        feature_dir=tmp_path / "feature",
        log_path=tmp_path / "log",
        lib_paths=(str(tmp_path / "max.lib"),),
        min_lib_paths=(str(tmp_path / "min.lib"),),
        sdc_path=tmp_path / "top.sdc",
        spef_path=str(tmp_path / "top.spef"),
        output_sdf=False,
        max_paths=100,
        corner="typical",
        rc="TYPICAL",
        temperature=25,
    )
    design = DesignInputSpec("", bundle_path=path, netlist_only=True)
    with corner_runner.isolated_corner_module(design, job.work_dir, job.feature_dir) as module:
        sta.run_timing_corner(module, job)
    opener.assert_called_once_with(path, load_mask="netlist_only")
    worker_db.run_sta.assert_called_once_with(
        job.config,
        {
            "output_sdf": 0,
            "reuse_liberty": True,
            "liberty_files": [*job.lib_paths, *job.min_lib_paths],
            "min_lib_paths": list(job.min_lib_paths),
            "sdc_file": str(job.sdc_path),
            "spef_file": job.spef_path,
            "temp_directory_path": str(job.work_dir),
            "output_timing_reports": 1,
            "output_timing_features": 1,
            "timing_path_limit": 20,
            "max_paths": 100,
            "timing_corner": "typical",
        },
    )
    publisher.assert_called_once_with(
        job.work_dir, job.report_dir, job.feature_dir, ("report", "structured"), output_sdf=False
    )
