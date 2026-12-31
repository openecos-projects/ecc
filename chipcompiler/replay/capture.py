"""Offline Replay publication. Tool callbacks never own the flow ledger."""

import json
import logging
import os
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_FILENAME
from chipcompiler.data.types import StepEnum, inserted_step_kind
from chipcompiler.replay import operations
from chipcompiler.replay.artifacts import freeze_input_geometry
from chipcompiler.replay.publish import UNCHANGED_LAYOUT, publish
from chipcompiler.replay.settings import SUPPORTED as SUPPORTED
from chipcompiler.replay.settings import read_settings as read_settings
from chipcompiler.replay.storage import atomic_json, read_pointer, replay_root, update_pointer
from chipcompiler.utility.file import write_bytes_atomic

INPUT_GEOMETRY_REF_STEPS = frozenset({StepEnum.ROUTING, StepEnum.FILLER})
ENV_KEYS = (
    "ECC_REPLAY_CAPTURE_DIR",
    "ECC_REPLAY_SHARED_GEOMETRY",
    "ECC_REPLAY_START_NS",
    "ECC_REPLAY_STEP",
    "ECC_REPLAY_OFFSET_NS",
    "ECC_REPLAY_SAMPLE_ITERATIONS",
)
logger = logging.getLogger(__name__)


def capture_placement_result(
    workspace, step, ecc_module, native: operations.NativeCapture | None = None
) -> None:
    """Finalize terminal Place Replay without invoking routing/map evaluation."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    capture = Path(directory)
    committed = None
    try:
        from chipcompiler.data.step import StepMetrics
        from chipcompiler.data.workspace.layout import StepInput

        if native is None:
            native = operations.default_native()

        scratch = capture / "placement"
        scratch.mkdir()
        saved = replace(
            step,
            input=StepInput(def_=step.output.def_, verilog=step.output.verilog),
            data=replace(step.data, dir=scratch),
            feature=replace(step.feature, dir=scratch, db=scratch / "placement.db.json"),
            analysis=replace(step.analysis, qor_metrics=scratch / "metrics.json"),
        )
        committed = native.create_db_engine(workspace, saved)
        if committed is None:
            raise ValueError("Cannot load committed placement for Replay")
        capture_native(committed, final=True)
        committed.feature_sammry(json_path=saved.feature.db or "")
        metrics = StepMetrics()
        metrics.data = native.build_metrics_db(workspace, saved)
        if not native.save_qor_metrics(workspace, saved, metrics):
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


def _write_endpoint(
    envelope: Path, payload: dict, *, final: bool = False, subflow: str | None = None
) -> None:
    atomic_json(
        envelope,
        {
            "sequence": 0,
            "elapsed_ns": time.monotonic_ns() - int(os.environ["ECC_REPLAY_START_NS"]),
            "phase": "committed_database" if final else "input_database",
            "subflow": subflow or ("save data" if final else "load data"),
            "state_domain": "native_committed" if final else "native_input",
            "objects": {},
            **payload,
        },
    )


def capture_native(
    ecc_module: operations.CaptureDatabase,
    *,
    final: bool = False,
    subflow: str | None = None,
    force_full: bool = False,
    final_geometry_manifest: Path | None = None,
) -> None:
    """Capture the actual loaded/committed database, including no-op macro steps."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    path = Path(directory)
    try:
        shared = not force_full and os.environ.get("ECC_REPLAY_SHARED_GEOMETRY") == "1"
        envelope = path / ("native-final.json" if final else "native-input.json")
        manifest = (
            final_geometry_manifest
            if final
            else path.parent / "input_geometry" / GEOMETRY_MANIFEST_FILENAME
        )
        if shared:
            payload = {"scope": "shared_geometry"}
        elif not force_full and manifest is not None and manifest.is_file():
            if not final and envelope.is_file():
                return  # Already recorded when the input bundle was frozen.
            payload = {"scope": "geometry_ref", "geometry_ref": "final" if final else "input"}
        else:
            raw = ecc_module.ecc.replay_geometry()
            if not isinstance(raw, str):
                raise ValueError("Expected native Replay geometry JSON text")
            path.mkdir(parents=True, exist_ok=True)
            target = envelope.with_suffix(".objects.raw")
            write_bytes_atomic(target, raw.encode("utf-8"))
            payload = {"objects_file": target.name, "has_objects": raw.strip() != "{}"}
        _write_endpoint(envelope, payload, final=final, subflow=subflow)
    except Exception as error:
        logger.warning("Replay database capture failed: %s", error)
        # A failed terminal sample must never publish an earlier algorithm frame.
        try:
            atomic_json(path / "error.json", {"error": str(error)})
        except OSError:
            logger.warning("Cannot write Replay failure marker", exc_info=True)


def capture_step_database(
    workspace, step, *, final: bool = False, create_db_engine: operations.OpenDatabase | None = None
) -> None:
    """Load a real input or committed DEF through ECC for tools outside ECC's runner."""
    directory = os.environ.get("ECC_REPLAY_CAPTURE_DIR")
    if not directory:
        return
    from chipcompiler.data.workspace.layout import StepInput

    source = (
        replace(step, input=StepInput(def_=step.output.def_, verilog=step.output.verilog))
        if final
        else step
    )
    module = None
    try:
        if create_db_engine is None:
            create_db_engine = operations.default_native().create_db_engine
        module = create_db_engine(workspace, source)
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


def clear_capture_environment() -> dict[str, str]:
    return {key: os.environ.pop(key) for key in tuple(os.environ) if key.startswith("ECC_REPLAY_")}


@contextmanager
def capture_step(
    workspace,
    step,
    *,
    attempt_id: str | None = None,
    managed_by_parent: bool = False,
    native: operations.NativeProvider | None = None,
    resolve_input_geometry: operations.InputGeometryResolver | None = None,
    published_spefs: operations.SpefReader | None = None,
):
    """Freeze Replay settings per execution and clear inherited capture state for every tool."""
    managed_by_parent = managed_by_parent or attempt_id is not None
    previous = clear_capture_environment()
    root = replay_root(step)
    outcome = {"ok": False}
    started = time.monotonic_ns()
    started_unix_ns = time.time_ns()
    attempt = attempt_id
    capture_started_fs_ns = None
    step_kind = inserted_step_kind(step.name) or step.name
    shared_geometry_expected = (
        step_kind in UNCHANGED_LAYOUT
        and getattr(getattr(step, "output", None), "geometry_manifest", None) is not None
    )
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
                elif step_kind in INPUT_GEOMETRY_REF_STEPS:
                    resolver = resolve_input_geometry or operations.default_input_geometry
                    try:
                        source = resolver(workspace, step)
                        if source is not None:
                            freeze_input_geometry(source, capture.parent / "input_geometry")
                            # External routers only reload the final database in this worker.
                            _write_endpoint(
                                capture / "native-input.json",
                                {"scope": "geometry_ref", "geometry_ref": "input"},
                            )
                    except (OSError, ValueError, RuntimeError) as error:
                        logger.warning("Using native Replay input for %s: %s", step.name, error)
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
                        published_spefs=published_spefs,
                    )
                    results.update(log_result)
                    results["capture_started_fs_ns"] = capture_started_fs_ns
                    if not outcome["ok"]:
                        from chipcompiler.replay.diagnostics import require_evidence

                        require_evidence(step.name, root / "attempts" / attempt, results)
                        input_def = getattr(getattr(step, "input", None), "def_", None)
                        if (
                            shared_geometry_expected
                            and "shared_geometry" not in results
                            and input_def
                            and Path(input_def).is_file()
                        ):
                            os.environ.pop("ECC_REPLAY_SHARED_GEOMETRY", None)
                            provider = native or operations.default_native
                            capture_step_database(
                                workspace, step, create_db_engine=provider().create_db_engine
                            )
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
                    if not outcome["ok"] and isinstance(error, ValueError):
                        logger.debug("Replay unavailable for %s: %s", step.name, error)
                    else:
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
