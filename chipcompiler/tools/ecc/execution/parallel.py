"""Full-corner STA with isolated native processes.

Parallel STA applies to every workspace's `sta` step. The generated STA
configuration supplies the upper bound; memory headroom limits dispatch.
"""

import os
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data.types import is_sta_step
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.runtime.supervisor.memory import get_process_rss_mb
from chipcompiler.runtime.worker.signals import arm_parent_death_signal
from chipcompiler.tools.ecc.corner_runner import (
    check_cancelled,
    corner_workers,
    emit_corner_progress,
    isolated_corner_module,
    run_corner_processes,
)
from chipcompiler.tools.ecc.corner_supervisor import Corner
from chipcompiler.tools.ecc.sta_artifacts import (
    copy_sta_artifact,
    record_sta_published_corners,
    run_sta_attempt,
    sta_signoff_item_corners,
)
from chipcompiler.utility import json_read
from chipcompiler.utility.binary_v3_toc import BUNDLE_DOMAIN, BinaryV3Toc, inspect_binary_v3
from chipcompiler.utility.log import redirect_stdio_to_file
from chipcompiler.utility.path import MissingPathError, require_path
from chipcompiler.utility.threads import env_thread_budget

from ..artifact_reuse import copy_design_file, existing_input_bundle, reusable_db_summary
from ..eccdb_module import EccDbModule
from ..layout_parameters import persist_layout_parameters
from ..native_guard import install_native_crash_guard
from .constraints import prepare_loaded_context
from .database import write_data

# SymbolTable, LibMastersPod, DesignGlobalPod, DesignInstancesPod,
# DesignNetlistCsrPod, DesignGeometryPod (entity table) and TechRulesOpaque.
_STA_CHUNKS = (0x1, 0x5, 0x6, 0x8, 0x9, 0xB, 0x1001)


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


def serial_timing_runner(module, total: int):
    completed = 0

    def execute(context, **job):
        nonlocal completed
        label = job["corner"]
        emit_corner_progress(completed, total, active=[label])
        started = time.monotonic()
        run_timing_corner(module, context, **job)
        completed += 1
        emit_corner_progress(completed, total, latest=label, elapsed_s=time.monotonic() - started)

    return execute


def _validate_sta_bundle(path: Path) -> BinaryV3Toc:
    try:
        toc = inspect_binary_v3(path)
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid STA Binary v3 bundle {path}: {error}") from error
    if toc.domain != BUNDLE_DOMAIN:
        raise ValueError(f"STA requires a self-contained Binary v3 bundle: {path}")
    for kind in _STA_CHUNKS:
        if not toc.has_chunk(kind):
            raise ValueError(
                f"Invalid STA Binary v3 bundle {path}: missing or invalid chunk {kind:#x}"
            )
    return toc


def _run_corner(db_config, snapshot, job, log_path):
    with isolated_corner_module(
        db_config, snapshot, job["work_dir"], job["feature_dir"], log_path, netlist_only=True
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


def _export_timing_summary(bundle: Path, destination: Path, log_path: Path) -> None:
    arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    module = EccDbModule()
    install_native_crash_guard(module, tool_id="ecc")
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
    run_corner_processes(
        _export_timing_summary,
        [(bundle, destination, log)],
        1,
        lambda: check_cancelled(workspace),
    )


def _publish_layout(directory, parameters, step, path, reuse_inputs, feature_step, log_path):
    from chipcompiler.replay.capture import capture_native

    arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    workspace = Workspace(directory=directory, parameters=parameters)
    module = EccDbModule()
    install_native_crash_guard(module, tool_id="ecc")
    module.load_data(path)
    if reuse_inputs and os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") != "1":
        capture_native(module)
    if not write_data(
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
    run_corner_processes(_publish_layout, [job], 1, lambda: check_cancelled(workspace))


class _ParallelTiming:
    def __init__(self, prepare_snapshot, workspace, step, workers, count, root):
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
        raw_mb = sum(toc.chunks[kind].raw_bytes for kind in _STA_CHUNKS) / 1024**2
        budget = env_thread_budget()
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
            if budget is not None:
                task["thread_number"] = max(1, budget // self.workers)
            for key in ("work_dir", "report_dir", "feature_dir"):
                task[key].mkdir(parents=True)
            log_path = (
                require_path(self.step.log.dir, "STA log directory") / f"sta-corner-{index}.log"
            )
            tasks.append((self.workspace.config.get("db", ""), snapshot, task, log_path))
        run_corner_processes(
            _run_corner,
            tasks,
            self.workers,
            lambda: check_cancelled(self.workspace),
            initial_memory_mb=4 * raw_mb,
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
    def execute() -> bool:
        items = collect_sta_signoff_items(workspace, step)
        record_sta_published_corners(step, sta_signoff_item_corners(items))
        if not step.analysis.dir:
            return False
        source = existing_input_bundle(step) if ecc_module is None else None
        toc = _validate_sta_bundle(source) if source is not None else None
        module = None
        try:
            if source is None:
                module = get_eda_instance(workspace, step, ecc_module)
                if module is None:
                    return False
            else:
                from chipcompiler.replay.capture import capture_native

                if os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1":
                    capture_native(EccDbModule())
                prepare_loaded_context(
                    workspace,
                    step,
                    None,
                    export_summary=partial(_bundle_timing_summary, workspace, step, source),
                )
            data_dir = require_path(step.data.dir, "STA data directory")
            data_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="ecc-sta-", dir=data_dir) as directory:
                root = Path(directory)
                snapshot = source or root / "design.edb"

                def prepare_snapshot():
                    nonlocal module
                    if toc is not None:
                        return snapshot, toc
                    assert module is not None
                    if module.save_data(snapshot, codec="none") is False:
                        raise ValueError(f"Cannot save STA Binary v3 bundle: {snapshot}")
                    if ecc_module is None:
                        module.close()
                        module = None
                    return snapshot, _validate_sta_bundle(snapshot)

                def save_outputs():
                    publish_sta_layout(
                        workspace,
                        step,
                        snapshot,
                        reuse_inputs=source is not None,
                        feature_step=False,
                    )
                    return persist_layout_parameters(
                        workspace, step, json_read(step.feature.db or "")
                    )

                proxy = _ParallelTiming(
                    prepare_snapshot, workspace, step, workers, len(items), root
                )
                return run_prepared_sta(
                    workspace,
                    step,
                    ecc_module,
                    proxy.run_timing,
                    signoff_items=items,
                    save_outputs=save_outputs if ecc_module is None else None,
                )
        except MissingPathError:
            return False
        finally:
            if ecc_module is None and module is not None:
                module.close()

    return run_sta_attempt(step, execute, workspace=workspace)
