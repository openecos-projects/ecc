"""Opt-in, offline Replay publication. Tool callbacks never own the flow ledger."""

import json
import logging
import os
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.types import StepEnum, inserted_step_kind
from chipcompiler.replay.publish import UNCHANGED_LAYOUT, publish
from chipcompiler.replay.storage import atomic_json, read_pointer, replay_root, update_pointer
from chipcompiler.rtl2gds.builder import rtl2gds_step_names
from chipcompiler.tools.geometry_display import step_geometry

SUPPORTED = frozenset(rtl2gds_step_names()) | {StepEnum.LEC}
ENV_KEYS = (
    "ECC_REPLAY_CAPTURE_DIR",
    "ECC_REPLAY_SHARED_GEOMETRY",
    "ECC_REPLAY_START_NS",
    "ECC_REPLAY_STEP",
    "ECC_REPLAY_OFFSET_NS",
    "ECC_REPLAY_SAMPLE_ITERATIONS",
)
logger = logging.getLogger(__name__)


def capture_placement_result(workspace, step, ecc_module) -> None:
    """Finalize terminal Place Replay without invoking routing/map evaluation."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    capture = Path(directory)
    committed = None
    try:
        from chipcompiler.data import StepInput, StepMetrics
        from chipcompiler.tools.ecc import runner
        from chipcompiler.tools.ecc.metrics import build_metrics_db, save_qor_metrics

        scratch = capture / "placement"
        scratch.mkdir()
        saved = replace(
            step,
            input=StepInput(def_=step.output.def_, verilog=step.output.verilog, db=step.output.db),
            data=replace(step.data, dir=scratch),
            feature=replace(step.feature, dir=scratch, db=scratch / "placement.db.json"),
            analysis=replace(step.analysis, qor_metrics=scratch / "metrics.json"),
        )
        committed = runner.create_db_engine(workspace, saved)
        if committed is None:
            raise ValueError("Cannot load committed placement for Replay")
        capture_native(committed, final=True)
        committed.feature_sammry(json_path=saved.feature.db or "")
        metrics = StepMetrics()
        metrics.data = build_metrics_db(workspace, saved)
        if not save_qor_metrics(workspace, saved, metrics):
            raise OSError("Cannot save terminal placement Replay metrics")
    except Exception as error:
        logger.warning("Terminal placement Replay capture failed: %s", error)
        try:
            atomic_json(Path(directory) / "error.json", {"error": str(error)})
        except OSError:
            logger.warning("Cannot write Replay failure marker", exc_info=True)
    finally:
        if committed is not None and committed is not ecc_module:
            try:
                committed.close()
            except Exception as error:
                logger.warning("Cannot close terminal placement Replay database: %s", error)


def capture_subflow(name: str, state: str) -> None:
    """Timestamp the real runner boundary, including stages without geometry changes."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    try:
        event = {
            "name": name,
            "state": state,
            "elapsed_ns": time.monotonic_ns() - int(os.environ["ECC_REPLAY_START_NS"]),
        }
        with (Path(directory) / "subflows.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, allow_nan=False) + "\n")
    except Exception:
        logger.warning("Cannot capture Replay subflow timing", exc_info=True)


def capture_native(
    ecc_module, *, final: bool = False, subflow: str | None = None, force_full: bool = False
) -> None:
    """Capture the actual loaded/committed database, including no-op macro steps."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    path = Path(directory)
    try:
        shared = not force_full and os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1"
        objects = (
            {} if shared else json.loads(getattr(ecc_module, "ecc", ecc_module).replay_geometry())
        )
        atomic_json(
            path / ("native-final.json" if final else "native-input.json"),
            {
                "sequence": 0,
                "elapsed_ns": time.monotonic_ns() - int(os.environ["ECC_REPLAY_START_NS"]),
                "phase": "committed_database" if final else "input_database",
                "subflow": subflow or ("save data" if final else "load data"),
                "state_domain": "native_committed" if final else "native_input",
                **({"scope": "shared_geometry"} if shared else {}),
                "objects": objects,
            },
        )
    except Exception as error:
        logger.warning("Replay database capture failed: %s", error)
        # A failed terminal sample must never publish an earlier algorithm frame.
        try:
            atomic_json(path / "error.json", {"error": str(error)})
        except OSError:
            logger.warning("Cannot write Replay failure marker", exc_info=True)


def capture_step_database(workspace, step, *, final: bool = False) -> None:
    """Load a real input or committed DEF through ECC for tools outside ECC's runner."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    from chipcompiler.data import StepInput
    from chipcompiler.tools.ecc import runner

    source = (
        replace(
            step,
            input=StepInput(def_=step.output.def_, verilog=step.output.verilog, db=step.output.db),
        )
        if final
        else step
    )
    module = None
    try:
        module = runner.create_db_engine(workspace, source)
        if module is None:
            raise ValueError("Cannot load step database for Replay")
        capture_native(module, final=final)
    except Exception as error:
        logger.warning("Replay database capture failed: %s", error)
        try:
            atomic_json(Path(directory) / "error.json", {"error": str(error)})
        except OSError:
            logger.warning("Cannot write Replay failure marker", exc_info=True)
    finally:
        if module is not None:
            try:
                module.close()
            except Exception as error:
                logger.warning("Cannot close Replay database capture: %s", error)


def anchor_native_capture() -> str | None:
    if not os.environ.get("ECC_REPLAY_CAPTURE_DIR"):
        return None
    try:
        offset = str(time.monotonic_ns() - int(os.environ["ECC_REPLAY_START_NS"]))
        os.environ["ECC_REPLAY_OFFSET_NS"] = offset
        return offset
    except Exception:
        os.environ.pop("ECC_REPLAY_OFFSET_NS", None)
        logger.warning("Cannot anchor native Replay timing", exc_info=True)
        return None


def read_settings(workspace) -> bool:
    """Read the canonical ECC CLI parameter; missing means disabled."""
    data = workspace.parameters.data.get("replay", {})
    if not isinstance(data, dict) or type(data.get("enabled", False)) is not bool:
        raise ValueError("replay.enabled must be a boolean")
    return data.get("enabled", False)


def clear_capture_environment() -> dict[str, str]:
    return {key: os.environ.pop(key) for key in tuple(os.environ) if key.startswith("ECC_REPLAY_")}


@contextmanager
def capture_step(
    workspace, step, *, attempt_id: str | None = None, managed_by_parent: bool = False
):
    """Freeze opt-in per execution and clear inherited capture state for every tool."""
    managed_by_parent = managed_by_parent or attempt_id is not None
    previous = clear_capture_environment()
    root = replay_root(step)
    outcome = {"ok": False}
    started = time.monotonic_ns()
    started_unix_ns = time.time_ns()
    attempt = attempt_id
    capture_started_fs_ns = None
    step_kind = inserted_step_kind(step.name) or step.name
    shared_geometry_expected = step_kind in UNCHANGED_LAYOUT and step_geometry(step) is not None
    enabled = False
    log_capture = None
    try:
        try:
            from chipcompiler.replay.completion import prepare

            if not managed_by_parent:
                attempt = prepare(workspace, step)
            enabled = attempt is not None and root is not None
            if attempt is not None and root is not None:
                if read_pointer(root).get("attempt_id") != attempt:
                    raise ValueError("Replay attempt was superseded before capture")
                capture = root / "attempts" / attempt / "capture"
                capture.mkdir(parents=True)
                from chipcompiler.replay.metrics import capture_baseline

                atomic_json(capture.parent / "baseline.json", capture_baseline(step))
                # Reports and this marker share the filesystem clock. NFS mtime
                # can lag the client's wall clock even for a newly written file.
                capture_started_fs_ns = (capture.parent / "baseline.json").stat().st_mtime_ns
                interval = workspace.parameters.data.get("replay", {}).get(
                    "sample_every_iterations", 30
                )
                if type(interval) is not int or interval <= 0:
                    raise ValueError("replay.sample_every_iterations must be a positive integer")
                os.environ.update(
                    ECC_REPLAY_CAPTURE_DIR=str(capture),
                    ECC_REPLAY_START_NS=str(started),
                    ECC_REPLAY_STEP=step.name,
                    ECC_REPLAY_SAMPLE_ITERATIONS=str(interval),
                )
                if shared_geometry_expected:
                    os.environ["ECC_REPLAY_SHARED_GEOMETRY"] = "1"
                from chipcompiler.replay.log import LogCapture

                log_capture = LogCapture.start(workspace, step, capture.parent, started)
        except Exception as error:
            logger.warning("Replay setup failed for %s: %s", step.name, error)
            clear_capture_environment()
            enabled = False
            if root is not None and attempt is not None:
                try:
                    update_pointer(
                        root,
                        {"status": "unavailable", "attempt_id": attempt, "reason": str(error)},
                        expected=attempt,
                    )
                except OSError:
                    logger.warning("Cannot record Replay setup failure", exc_info=True)
        from chipcompiler.replay.log import active_log

        token = active_log.set(log_capture)
        try:
            yield outcome
        finally:
            active_log.reset(token)
    finally:
        log_result = {}
        if log_capture is not None:
            try:
                log_result = log_capture.finish()
            except Exception as error:
                logger.warning("Replay log finalization failed: %s", error)
                log_result = {"log_unavailable": str(error)}
        try:
            if (
                enabled
                and root is not None
                and attempt is not None
                and capture_started_fs_ns is not None
            ):
                try:
                    from chipcompiler.replay.results import collect_results

                    results = collect_results(
                        step,
                        root / "attempts" / attempt,
                        capture_started_fs_ns,
                        workspace.directory,
                    )
                    results.update(log_result)
                    results["capture_started_fs_ns"] = capture_started_fs_ns
                    if not outcome["ok"]:
                        from chipcompiler.replay.diagnostics import require_evidence

                        require_evidence(step.name, root / "attempts" / attempt, results)
                        inputs = getattr(step, "input", None)
                        if (
                            shared_geometry_expected
                            and "shared_geometry" not in results
                            and any(
                                path and Path(path).is_file()
                                for path in (
                                    getattr(inputs, "db", None),
                                    getattr(inputs, "def_", None),
                                )
                            )
                        ):
                            os.environ.pop("ECC_REPLAY_SHARED_GEOMETRY", None)
                            capture_step_database(workspace, step)
                    publish(
                        root,
                        attempt,
                        step.name,
                        step.tool,
                        time.monotonic_ns() - started,
                        results=results,
                        started_unix_ns=started_unix_ns,
                        defer_completion=True,
                    )
                    if not managed_by_parent:
                        from chipcompiler.replay.completion import finalize

                        finalize(
                            workspace, step, attempt, "Success" if outcome["ok"] else "Incomplete"
                        )
                except Exception as error:
                    logger.warning("Replay unavailable for %s: %s", step.name, error)
                    try:
                        update_pointer(
                            root,
                            {
                                "schema": "ecos.replay.v1",
                                "status": "unavailable",
                                "attempt_id": attempt,
                                "reason": str(error),
                            },
                            expected=attempt,
                        )
                    except OSError:
                        logger.warning(
                            "Cannot publish Replay failure; recording remains incomplete",
                            exc_info=True,
                        )
                    finally:
                        from chipcompiler.replay.retention import discard_capture

                        discard_capture(root, attempt)
        finally:
            if not managed_by_parent:
                from chipcompiler.replay.retention import cleanup_replay

                cleanup_replay(step, attempt)
            clear_capture_environment()
            os.environ.update(previous)
