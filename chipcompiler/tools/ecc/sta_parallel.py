"""Full-corner STA with isolated native processes.

Parallel STA applies to every workspace's `sta` step. The generated STA
configuration supplies the upper bound; memory headroom limits dispatch.
"""

import json
import multiprocessing
import os
import shutil
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data import Workspace, is_sta_step
from chipcompiler.engine.memory import read_memory_status
from chipcompiler.engine.step.execution import get_process_rss_mb
from chipcompiler.engine.worker import arm_parent_death_signal as _arm_parent_death_signal
from chipcompiler.tools.ecc import runner, signoff
from chipcompiler.tools.ecc.artifact_reuse import (
    copy_design_file,
    existing_input_bundle,
    reusable_db_summary,
)
from chipcompiler.tools.ecc.binary_v3_toc import BUNDLE_DOMAIN, BinaryV3Toc, inspect_binary_v3
from chipcompiler.tools.ecc.layout_parameters import persist_layout_parameters
from chipcompiler.tools.ecc.sta_artifacts import (
    copy_sta_artifact,
    discard_sta_outputs,
    publish_sta_artifacts,
)
from chipcompiler.tools.ecc.sta_qor import sta_artifact_directory
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context
from chipcompiler.utility import json_read
from chipcompiler.utility.log import redirect_stdio_to_file
from chipcompiler.utility.path import MissingPathError, require_path
from chipcompiler.utility.threads import env_thread_budget, thread_budget

# SymbolTable, LibMastersPod, DesignGlobalPod, DesignInstancesPod,
# DesignNetlistCsrPod and TechRulesOpaque. ChunkBuilder writes schema major 1 for all.
_STA_CHUNKS = (0x1, 0x5, 0x6, 0x8, 0x9, 0x1001)


def sta_workers(workspace, step) -> int:
    if not is_sta_step(step):
        return 1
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


def _memory_headroom_mb():
    status = read_memory_status()
    return max(0, status.available_mb - max(1024, status.total_mb * 0.1))


def run_timing_corner(module, context, **job):
    from chipcompiler.replay.capture import anchor_native_capture
    from chipcompiler.replay.events import analysis_event

    analysis_event("corner_started", "run sta", context)
    anchor_native_capture()
    module.run_timing(**job)
    analysis_event("corner_completed", "run sta", context)


def _validate_sta_bundle(path: Path) -> BinaryV3Toc:
    try:
        toc = inspect_binary_v3(path)
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid STA Binary v3 bundle {path}: {error}") from error
    if toc.domain != BUNDLE_DOMAIN:
        raise ValueError(f"STA requires a self-contained Binary v3 bundle: {path}")
    for kind in _STA_CHUNKS:
        entry = toc.chunks.get(kind)
        if entry is None or entry.schema != 1 or entry.stored_bytes == 0:
            raise ValueError(
                f"Invalid STA Binary v3 bundle {path}: missing or invalid chunk {kind:#x}"
            )
    return toc


def _run_eccdb_corner(path: Path, job) -> None:
    from .eccdb_module import database_type

    database = database_type().open_binary(path, load_mask="netlist_only")
    modes = job["output_modes"]
    threads = job.get("thread_number")
    database.run_sta(
        config=job["config"],
        options={
            "liberty_files": [
                os.fspath(path) for path in (*job["lib_paths"], *job["min_lib_paths"])
            ],
            "min_lib_paths": [os.fspath(path) for path in job["min_lib_paths"]],
            "sdc_file": os.fspath(job["sdc_path"]),
            "spef_file": os.fspath(job["spef_path"]),
            "temp_directory_path": os.fspath(job["work_dir"]),
            "output_timing_reports": int("report" in modes),
            "output_timing_features": int("structured" in modes),
            "timing_path_limit": job.get("max_paths_per_analysis", 20),
            "max_paths": job["max_paths"],
            "timing_corner": job["corner"],
            **({"thread_number": threads} if threads is not None else {}),
        },
    )
    publish_sta_artifacts(job["work_dir"], job["report_dir"], job["feature_dir"], modes)


def _run_corner(snapshot, job, log_path):
    from chipcompiler.replay.capture import anchor_native_capture
    from chipcompiler.replay.events import analysis_event

    _arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    anchor_native_capture()
    context = job.get("replay_context", {})
    analysis_event("corner_started", "run sta", context)
    anchor_native_capture()
    _run_eccdb_corner(snapshot, job)
    analysis_event("corner_completed", "run sta", context)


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


def _check_cancelled(workspace):
    observer = getattr(workspace, "_runtime_flow_observer", None)
    callback = getattr(observer, "raise_if_cancelled", None)
    if callable(callback):
        callback()
    event = getattr(workspace, "_ecc_cancel_event", None)
    if event is not None and event.is_set():
        raise RuntimeError("STA cancelled")


def _run_processes(jobs, workers, check_cancelled, *, target=None, initial_memory_mb: float = 0.0):
    target = _run_corner if target is None else target
    context = multiprocessing.get_context("spawn")
    active = []
    pending = iter(jobs)
    exhausted = False
    estimated_memory = max(1024, get_process_rss_mb(os.getpid()) * 2, initial_memory_mb)
    try:
        while active or not exhausted:
            check_cancelled()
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
                    if _memory_headroom_mb() < estimated_memory + pending_memory:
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
                    raise RuntimeError(f"STA worker exited with {exitcode}; log: {log_path}")
            if active:
                time.sleep(0.05)
        check_cancelled()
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


def _export_timing_summary(bundle: Path, destination: Path, log_path: Path) -> None:
    from .eccdb_module import EccDbModule

    _arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    module = EccDbModule()
    module.load_data(bundle)
    if not module.feature_sammry(json_path=destination):
        raise RuntimeError(f"Cannot export current EccDB IO-cell count for {bundle}")


def _bundle_timing_summary(workspace, step, bundle: Path, destination: Path) -> None:
    summary = reusable_db_summary(step, bundle)
    if summary is not None:
        copy_design_file(summary, destination)
        return
    # The native summary materializes the database even on a partial read view.
    log = require_path(step.log.dir, "STA log directory") / "sta-timing-context.log"
    _run_processes(
        [(bundle, destination, log)],
        1,
        lambda: _check_cancelled(workspace),
        target=_export_timing_summary,
    )


def _publish_layout(directory, parameters, step, path, reuse_inputs, feature_step, log_path):
    from chipcompiler.replay.capture import capture_native

    from .eccdb_module import EccDbModule, database_type

    _arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    workspace = Workspace(directory=directory, parameters=parameters)
    module = EccDbModule(database_type().open_binary(path))
    if reuse_inputs and os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") != "1":
        capture_native(module)
    if not runner.write_data(
        workspace, step, module, reuse_inputs=reuse_inputs, feature_step=feature_step
    ):
        raise RuntimeError(f"Failed to publish STA layout for {path}")


def publish_sta_layout(workspace, step, path, *, reuse_inputs: bool, feature_step: bool):
    # Only the snapshot settings are needed in the child. Cancellation stays in the parent.
    log_path = require_path(step.log.dir, "STA log directory") / "sta-layout.log"
    job = (
        workspace.directory,
        workspace.parameters,
        step,
        path,
        reuse_inputs,
        feature_step,
        log_path,
    )
    _run_processes([job], 1, lambda: _check_cancelled(workspace), target=_publish_layout)


class _ParallelTiming:
    def __init__(
        self,
        prepare_snapshot: Callable[[], tuple[Path, BinaryV3Toc]],
        workspace,
        step,
        workers,
        count,
        root,
    ):
        self.prepare_snapshot = prepare_snapshot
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
        snapshot, toc = self.prepare_snapshot()
        tasks = []
        budget = env_thread_budget()
        for index, original in enumerate(self.jobs):
            root = self.root / str(index)
            job = dict(
                original,
                work_dir=root / "work",
                report_dir=root / "report",
                feature_dir=root / "feature",
            )
            if budget is not None:
                job["thread_number"] = max(1, budget // self.workers)
            for key in ("work_dir", "report_dir", "feature_dir"):
                job[key].mkdir(parents=True)
            log_path = (
                require_path(self.step.log.dir, "STA log directory") / f"sta-corner-{index}.log"
            )
            tasks.append((snapshot, job, log_path))
        raw_mb = sum(toc.chunks[kind].raw_bytes for kind in _STA_CHUNKS) / 1024**2
        _run_processes(
            tasks,
            self.workers,
            lambda: _check_cancelled(self.workspace),
            initial_memory_mb=raw_mb * 4.0,
        )
        for original, (_, job, _) in zip(self.jobs, tasks, strict=True):
            for key in ("report_dir", "feature_dir"):
                for artifact in job[key].iterdir():
                    if artifact.is_file():
                        copy_sta_artifact(artifact, Path(original[key]))


def run_parallel_sta(workspace, step, ecc_module, workers):
    items = runner.collect_sta_signoff_items(workspace, step)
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
    module = ecc_module
    try:
        input_bundle = existing_input_bundle(step) if ecc_module is None else None
        input_toc = _validate_sta_bundle(input_bundle) if input_bundle is not None else None
        if input_bundle is None and module is None:
            module = runner.create_db_engine(workspace, step)
            if module is None:
                return False

        from chipcompiler.replay.capture import capture_native

        if module is not None or os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1":
            capture_native(module)
        try:
            if input_bundle is None:
                prepare_timing_context(workspace, step, module)
            else:
                prepare_timing_context(
                    workspace,
                    step,
                    export_summary=partial(_bundle_timing_summary, workspace, step, input_bundle),
                )
            data_dir = require_path(step.data.dir, "STA data directory")
            with TemporaryDirectory(prefix="agent-sta-", dir=data_dir) as directory:
                root = Path(directory)
                snapshot = input_bundle if input_bundle is not None else root / "design.edb"

                def prepare_snapshot() -> tuple[Path, BinaryV3Toc]:
                    nonlocal module
                    if input_toc is not None:
                        return snapshot, input_toc
                    assert module is not None
                    if module.save_data(snapshot, codec="none") is False:
                        raise ValueError(f"Cannot save STA Binary v3 bundle: {snapshot}")
                    if ecc_module is None:
                        module.close()
                        module = None
                    return snapshot, _validate_sta_bundle(snapshot)

                def save_outputs() -> bool:
                    if ecc_module is not None:
                        return runner.save_data(
                            workspace=workspace,
                            step=step,
                            ecc_module=ecc_module,
                            feature_step=False,
                        )
                    publish_sta_layout(
                        workspace,
                        step,
                        snapshot,
                        reuse_inputs=input_bundle is not None,
                        feature_step=False,
                    )
                    persist_layout_parameters(workspace, step, json_read(step.feature.db or ""))
                    return True

                timing = _ParallelTiming(
                    prepare_snapshot, workspace, step, workers, len(items), root
                )
                succeeded = signoff.run_prepared_sta(
                    workspace,
                    step,
                    ecc_module,
                    timing.run_timing,
                    signoff_items=items,
                    save_outputs=save_outputs,
                )
                return succeeded
        except MissingPathError:
            return False
    finally:
        if ecc_module is None and module is not None:
            module.close()
        if not succeeded:
            for path in destinations:
                discard_sta_outputs(path)
            if analysis.is_dir():
                shutil.rmtree(analysis)
