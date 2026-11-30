"""Full-corner STA with isolated native processes.

Parallel STA applies to every workspace's `sta` step. The generated STA
configuration supplies the upper bound; memory headroom limits dispatch.
"""

import shutil
import struct
import sys
import time
from binascii import crc32
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data import is_sta_step
from chipcompiler.engine.memory import get_process_rss_mb
from chipcompiler.tools.ecc import runner
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.sta_artifacts import (
    copy_sta_artifact,
    discard_sta_outputs,
    publish_sta_artifacts,
)
from chipcompiler.tools.ecc.sta_qor import sta_artifact_directory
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


_BINARY_V3_HEADER = struct.Struct("<8sHHHHQQQQQII")
_BINARY_V3_CHUNK = struct.Struct("<IHHBBHIQQQ")
# Symbols, masters, design global/instances/netlist, and technology rules.
_STA_BUNDLE_CHUNKS = {0x1, 0x5, 0x6, 0x8, 0x9, 0x1001}


def _eccdb_snapshot(snapshot: Path) -> Path | None:
    if snapshot.suffix == ".edb" or (snapshot.name == "eccdb_bundle" and snapshot.is_file()):
        return snapshot
    for path in (
        snapshot / "design.edb",
        snapshot / "eccdb_bundle" / "design.edb",
        snapshot / "eccdb_bundle",
    ):
        if path.is_file():
            return path
    return None


def _validate_sta_bundle(path: Path) -> None:
    with path.open("rb") as stream:
        data = stream.read(_BINARY_V3_HEADER.size)
        if len(data) != _BINARY_V3_HEADER.size:
            raise ValueError(f"Truncated STA Binary v3 header: {path}")
        magic, major, _, domain, _, _, _, _, _, toc, count, checksum = _BINARY_V3_HEADER.unpack(
            data
        )
        if magic != b"ECCDB\x03\x00\x00" or major != 3 or crc32(data[:-4]) != checksum:
            raise ValueError(f"Invalid STA Binary v3 header: {path}")
        if domain != 4:
            raise ValueError(f"STA requires a self-contained Binary v3 bundle: {path}")
        size = os.fstat(stream.fileno()).st_size
        if toc < _BINARY_V3_HEADER.size or toc % 8 or size - toc != count * _BINARY_V3_CHUNK.size:
            raise ValueError(f"Invalid STA Binary v3 chunk table: {path}")
        stream.seek(toc)
        chunks = set()
        previous_end = _BINARY_V3_HEADER.size
        for _ in range(count):
            kind, schema, _, _, _, _, _, offset, stored, _ = _BINARY_V3_CHUNK.unpack(
                stream.read(_BINARY_V3_CHUNK.size)
            )
            if offset % 8 or offset < previous_end or offset + stored > toc:
                raise ValueError(f"Invalid STA Binary v3 chunk bounds: {path}")
            previous_end = offset + stored
            if schema == 1 and stored:
                chunks.add(kind)
        if missing := _STA_BUNDLE_CHUNKS - chunks:
            raise ValueError(f"STA Binary v3 missing required chunks {sorted(missing)}: {path}")


def _run_eccdb_corner(path: Path, job) -> None:
    from .eccdb_module import database_type

    database = database_type().open_binary(path, load_mask="netlist_only")
    modes = job["output_modes"]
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
            "timing_path_limit": job["max_paths_per_analysis"],
            "max_paths": job["max_paths"],
            "timing_corner": job["corner"],
        },
    )
    publish_sta_artifacts(job["work_dir"], job["report_dir"], job["feature_dir"], modes)


def _run_corner(db_config, snapshot, job, log_path):
    from chipcompiler.replay.capture import anchor_native_capture

    _arm_parent_death_signal()
    redirect_stdio_to_file(str(log_path))
    anchor_native_capture()
    if (bundle := _eccdb_snapshot(Path(snapshot))) is not None:
        _run_eccdb_corner(bundle, job)
        return

    module = ECCToolsModule()
    try:
        module.init_config(db_config, job["work_dir"], job["feature_dir"])
        if not module.load_data(snapshot):
            raise RuntimeError("STA worker failed to load candidate database snapshot")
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
        native = getattr(self.module, "eccdb_database", None) is not None
        snapshot = self.root / ("design.edb" if native else "snapshot")
        self.module.save_data(snapshot)
        if (bundle := _eccdb_snapshot(snapshot)) is not None:
            _validate_sta_bundle(bundle)
            snapshot = bundle
        elif not self.module.is_db_data_exists(snapshot):
            raise RuntimeError("STA candidate database snapshot is incomplete")
        tasks = []
        for index, original in enumerate(self.jobs):
            root = self.root / str(index)
            job = dict(
                original,
                work_dir=root / "work",
                report_dir=root / "report",
                feature_dir=root / "feature",
            )
            for key in ("work_dir", "report_dir", "feature_dir"):
                job[key].mkdir(parents=True)
            log_path = (
                require_path(self.step.log.dir, "STA log directory") / f"sta-corner-{index}.log"
            )
            tasks.append((self.workspace.config.get("db", ""), snapshot, job, log_path))
        run_corner_processes(
            _run_corner, tasks, self.workers, lambda: check_cancelled(self.workspace)
        )
        for original, (_, _, job, _) in zip(self.jobs, tasks, strict=True):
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
    try:
        module = runner.get_eda_instance(workspace, step, ecc_module)
        if module is None:
            return False
        try:
            data_dir = require_path(step.data.dir, "STA data directory")
            data_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="ecc-sta-", dir=data_dir) as directory:
                proxy = _ParallelTiming(
                    module, workspace, step, workers, len(items), Path(directory)
                )
                succeeded = runner.run_prepared_sta(workspace, step, module, proxy.run_timing)
                return succeeded
        except MissingPathError:
            return False
    finally:
        if not succeeded:
            for path in destinations:
                discard_sta_outputs(path)
            if analysis.is_dir():
                shutil.rmtree(analysis)
