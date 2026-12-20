"""Full-corner STA with isolated native processes.

Parallel STA applies to every workspace's `sta` step. The generated STA
configuration supplies the upper bound; memory headroom limits dispatch.
"""

import shutil
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.analysis.qor.sta import sta_artifact_directory
from chipcompiler.data.types import is_sta_step
from chipcompiler.runtime.supervisor.memory import get_process_rss_mb
from chipcompiler.tools.ecc.corner_runner import (
    check_cancelled,
    corner_workers,
    isolated_corner_module,
    run_corner_processes,
)
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.sta_artifacts import copy_sta_artifact, discard_sta_outputs
from chipcompiler.utility.path import MissingPathError, require_path


def sta_workers(workspace, step) -> int:
    if not is_sta_step(step):
        return 1
    return corner_workers(workspace)


def run_timing_corner(module, context, **job):
    from chipcompiler.replay.capture import anchor_native_capture
    from chipcompiler.replay.events import analysis_event

    analysis_event("corner_started", "run sta", context)
    anchor_native_capture()
    module.run_timing(**job)
    analysis_event("corner_completed", "run sta", context)


def _run_corner(db_config, snapshot, job, log_path):
    with isolated_corner_module(
        db_config, snapshot, job["work_dir"], job["feature_dir"], log_path
    ) as module:
        job.pop("supervision", None)
        context = job.pop("replay_context")
        run_timing_corner(module, context, **job)


def get_sta_process_rss_mb(pid):
    pending = [pid]
    seen = set()
    rss = 0.0
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        rss += get_process_rss_mb(current)
        for path in Path(f"/proc/{current}/task").glob("*/children"):
            with suppress(OSError, ValueError):
                pending.extend(int(value) for value in path.read_text().split())
    return rss


def track_sta_process_memory(pid, stop_event, peak_memory):
    while True:
        peak_memory[0] = max(peak_memory[0], get_sta_process_rss_mb(pid))
        if stop_event.wait(0.1):
            return


class _ParallelTiming:
    def __init__(self, module, workspace, step, workers, count, root):
        self.module = module
        self.workspace = workspace
        self.step = step
        self.workers = workers
        self.count = count
        self.root = root
        self.jobs = []

    def run_timing(self, replay_context, **job):
        # The last call is the barrier: run_sta cannot mark success early.
        self.jobs.append({**job, "replay_context": replay_context})
        if len(self.jobs) != self.count:
            return
        snapshot = self.root / "snapshot"
        self.module.save_data(snapshot)
        if not self.module.is_db_data_exists(snapshot):
            raise RuntimeError("STA database snapshot is incomplete")
        tasks = []
        for index, original in enumerate(self.jobs):
            root = self.root / str(index)
            context = original["replay_context"]
            task: dict = dict(
                original,
                supervision=Corner(
                    "sta",
                    str(original["corner"]),
                    str(context.get("rc_corner", "")),
                    str(context.get("temperature_c", "")),
                ),
                work_dir=root / "work",
                report_dir=root / "report",
                feature_dir=root / "feature",
            )
            for key in ("work_dir", "report_dir", "feature_dir"):
                task[key].mkdir(parents=True)
            log_path = (
                require_path(self.step.log.dir, "STA log directory") / f"sta-corner-{index}.log"
            )
            tasks.append((self.workspace.config.get("db", ""), snapshot, task, log_path))
        run_corner_processes(
            _run_corner, tasks, self.workers, lambda: check_cancelled(self.workspace)
        )
        for original, (_, _, job, _) in zip(self.jobs, tasks, strict=True):
            for key in ("report_dir", "feature_dir"):
                for artifact in job[key].iterdir():
                    if artifact.is_file():
                        copy_sta_artifact(artifact, Path(original[key]))


def run_parallel_sta(
    workspace,
    step,
    ecc_module,
    workers,
    *,
    collect_sta_signoff_items,
    get_eda_instance,
    run_prepared_sta,
):
    items = collect_sta_signoff_items(workspace, step)
    destinations = []
    for item in items:
        for root in (step.report.dir, step.feature.dir):
            path = sta_artifact_directory(
                root or "", item["corner"], item["temperature"], item["rcx_corner"]
            )
            if path is not None:
                destinations.append(path)
                discard_sta_outputs(path)
    # A failed rerun must not expose old aggregate metrics as current evidence.
    try:
        analysis = require_path(step.analysis.dir, "STA analysis directory")
    except MissingPathError:
        return False
    if analysis.is_dir():
        for path in analysis.iterdir():
            if path.is_file():
                path.unlink()
    succeeded = False
    try:
        module = get_eda_instance(workspace, step, ecc_module)
        if module is None:
            return False
        try:
            data_dir = require_path(step.data.dir, "STA data directory")
            data_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="ecc-sta-", dir=data_dir) as directory:
                proxy = _ParallelTiming(
                    module, workspace, step, workers, len(items), Path(directory)
                )
                succeeded = run_prepared_sta(workspace, step, module, proxy.run_timing)
                return succeeded
        except MissingPathError:
            return False
    finally:
        if not succeeded:
            for path in destinations:
                discard_sta_outputs(path)
            if analysis.is_dir():
                shutil.rmtree(analysis)
