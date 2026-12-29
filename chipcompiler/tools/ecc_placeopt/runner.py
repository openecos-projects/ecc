"""Subprocess runner for standalone C++20 ecc-placeopt."""

import gzip
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import zlib
from pathlib import Path

from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import EccOutput, EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context
from chipcompiler.utility import JsonReadError, json_read
from chipcompiler.utility.compressed_io import compress_file_atomic, move_file_atomic
from chipcompiler.utility.path import MissingPathError, require_path

from .builder import (
    PlaceOptSubFlow,
    build_placeopt_argv,
    placeopt_macro_ppa_path,
    placeopt_macro_tcl_path,
    placeopt_staging_def,
    placeopt_staging_verilog,
    placeopt_telemetry_path,
    resolve_step_mode,
)
from .metrics import build_step_metrics, parse_telemetry_json
from .utility import get_placeopt_not_found_error, get_placeopt_runtime, is_eda_exist

__all__ = ["run_step"]

logger = logging.getLogger(__name__)

_FATAL_LOG_MARKERS = (
    "*** ",
    "terminate called after throwing",
    "ecc-placeopt: ",
)


def _termination_reason(returncode: int) -> str:
    if returncode >= 0:
        return f"exit_code={returncode}"
    signum = -returncode
    try:
        signame = signal.Signals(signum).name
    except ValueError:
        signame = "UNKNOWN"
    return f"signal={signame}({signum})"


def _first_fatal_log_line(log_path: str | Path) -> str:
    last = ""
    try:
        with open(log_path, errors="replace") as stream:
            for line in stream:
                stripped = line.strip()
                if stripped.startswith(_FATAL_LOG_MARKERS):
                    last = stripped
    except OSError:
        pass
    return last


def _delete_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _published_paths(step: EccStep) -> list[Path]:
    output = step.output
    if not isinstance(output, EccOutput):
        return []
    candidates = [
        output.def_,
        output.verilog,
        output.gds,
        output.db,
        output.json,
        output.geometry,
        output.image,
        step.report.step,
    ]
    return [Path(value) for value in candidates if value]


def _delete_published_outputs(step: EccStep) -> None:
    for path in _published_paths(step):
        try:
            _delete_path(path)
        except OSError:
            logger.warning("Failed to delete stale ecc-placeopt output %s", path, exc_info=True)


def _is_gzip_file(path: Path) -> bool:
    if path.suffix == ".gz":
        return True
    try:
        with path.open("rb") as raw:
            return raw.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def _prepare_input_def(input_def: Path | None, workdir: Path) -> tuple[Path | None, bool]:
    """Decompress a ``.def.gz`` input into a unique temp file in *workdir*.

    Returns ``(resolved_path, created_temp_file)`` so callers only delete
    files they actually created and never collide with user files named
    ``input.def``.
    """
    if input_def is None:
        return None, False
    source = Path(input_def)
    if not source.is_file() or not _is_gzip_file(source):
        return source, False
    workdir.mkdir(parents=True, exist_ok=True)
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            delete=False,
            dir=workdir,
            prefix=".input_",
            suffix=".def",
        ) as dst:
            staged = Path(dst.name)
            with gzip.open(source, "rb") as src:
                shutil.copyfileobj(src, dst, 256 * 1024)
    except Exception:
        if staged is not None:
            _delete_path(staged)
        raise
    return staged, True


def _publish_artifact(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix == ".gz":
        compress_file_atomic(source, target, remove_source=True)
    else:
        move_file_atomic(source, target)


def _publish_input_copy(source: Path, target: Path) -> None:
    """Publish *source* to *target* with plain <-> ``.gz`` encoding conversion."""
    target.parent.mkdir(parents=True, exist_ok=True)
    src_gz = _is_gzip_file(source)
    dst_gz = target.suffix == ".gz"
    if src_gz == dst_gz:
        tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
        try:
            shutil.copy2(source, tmp)
            move_file_atomic(tmp, target)
        finally:
            if tmp.exists():
                _delete_path(tmp)
    elif not src_gz and dst_gz:
        compress_file_atomic(source, target, remove_source=False)
    else:
        tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
        try:
            with gzip.open(source, "rb") as src, tmp.open("wb") as dst:
                shutil.copyfileobj(src, dst, 256 * 1024)
            move_file_atomic(tmp, target)
        finally:
            if tmp.exists():
                _delete_path(tmp)


def _macro_placement_skipped(step: EccStep) -> bool:
    ppa_path = placeopt_macro_ppa_path(step)
    if not ppa_path.is_file():
        return False
    payload = json_read(ppa_path)
    return isinstance(payload, dict) and payload.get("executed") is False


def _needs_geometry_snapshot(step: EccStep) -> bool:
    from chipcompiler.tools.geometry import SNAPSHOT_STEPS

    return (
        step.output.geometry is not None
        and step.output.geometry_manifest is not None
        and step.name in SNAPSHOT_STEPS
    )


def _export_geometry_snapshot(workspace: Workspace, step: EccStep, def_path: Path | None) -> bool:
    """Export the step's GUI/ECOS Studio geometry snapshot via ECCToolsModule."""
    if not _needs_geometry_snapshot(step):
        return True
    if def_path is None or not def_path.is_file():
        logger.error("Cannot export geometry snapshot for %s: missing DEF %s", step.name, def_path)
        return False

    from chipcompiler.tools.ecc import runner as ecc_runner
    from chipcompiler.tools.ecc.geometry_reuse import publish_reused_geometry
    from chipcompiler.tools.ecc.headless import headless_requested
    from chipcompiler.tools.ecc.module import ECCToolsModule

    if not headless_requested() and publish_reused_geometry(workspace, step):
        return True

    ecc_module = ECCToolsModule()
    try:
        ecc_module.init_config(
            db_config=workspace.config.get("db") or "",
            output_dir=step.data.dir or "",
            feature_dir=step.feature.dir or "",
        )
        ecc_module.init_techlef(workspace.pdk.tech or "")
        ecc_module.init_lefs(list(workspace.pdk.lefs or []))
        if not ecc_module.read_def(str(def_path)):
            logger.error("Failed to read DEF %s for geometry snapshot of %s", def_path, step.name)
            return False
        return ecc_runner._save_geometry_snapshot(workspace, step, ecc_module)
    finally:
        close = getattr(ecc_module, "close", None)
        if callable(close):
            close()


def run_step(
    workspace: Workspace,
    step: EccStep,
    ecc_module: object | None = None,
) -> bool:
    """Execute ``ecc-placeopt`` for *step* and publish verified outputs."""
    del ecc_module

    subflow = PlaceOptSubFlow(workspace=workspace, workspace_step=step)
    run_stage, save_stage = subflow.stages()
    subflow.reset_stages()
    _delete_published_outputs(step)

    if not is_eda_exist():
        logger.error(
            "ecc-placeopt unavailable for step %s: %s",
            step.name,
            get_placeopt_not_found_error(),
        )
        subflow.update_step(step_name=run_stage, state=StateEnum.Invalid)
        return False

    command, env = get_placeopt_runtime()
    spec = resolve_step_mode(workspace, step)

    staging_def = placeopt_staging_def(step)
    staging_verilog = placeopt_staging_verilog(step)
    workdir = staging_def.parent
    workdir.mkdir(parents=True, exist_ok=True)
    telemetry_path = placeopt_telemetry_path(step)
    telemetry_path.parent.mkdir(parents=True, exist_ok=True)

    log_path = Path(step.log.file) if step.log.file else workdir / f"{step.name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        output_def = require_path(step.output.def_, "placeopt output DEF")
        output_verilog = (
            require_path(step.output.verilog, "placeopt output verilog")
            if spec.writes_verilog
            else None
        )
    except MissingPathError as exc:
        logger.error("ecc-placeopt output path missing for step %s: %s", step.name, exc)
        subflow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
        return False

    _delete_path(staging_def)
    _delete_path(staging_verilog)
    _delete_path(telemetry_path)
    if step.report.dir is not None:
        _delete_path(placeopt_macro_ppa_path(step))
    if spec.mode == "macro_placement" and step.output.dir is not None:
        _delete_path(placeopt_macro_tcl_path(step))

    subflow.update_step(step_name=run_stage, state=StateEnum.Ongoing)

    if spec.needs_sta:
        prepare_timing_context(workspace, step)

    prepared_def: Path | None = None
    created_temp_input = False
    try:
        try:
            prepared_def, created_temp_input = _prepare_input_def(step.input.def_, workdir)
            argv = build_placeopt_argv(
                workspace,
                step,
                input_def=prepared_def,
                output_def=staging_def,
                output_verilog=staging_verilog if spec.writes_verilog else None,
                telemetry_json=telemetry_path,
                mode_spec=spec,
            )
        except (OSError, ValueError, JsonReadError, zlib.error, EOFError) as exc:
            logger.error("Invalid ecc-placeopt configuration for step %s: %s", step.name, exc)
            subflow.update_step(step_name=run_stage, state=StateEnum.Invalid)
            return False

        full_cmd = [*command, *argv]
        logger.info("Running ecc-placeopt for step %s (mode=%s)", step.name, spec.mode)

        try:
            with log_path.open("ab") as log_stream:
                result = subprocess.run(
                    full_cmd,
                    cwd=str(workdir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_stream,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
        except OSError as exc:
            logger.error("Failed to launch ecc-placeopt for step %s: %s", step.name, exc)
            subflow.update_step(step_name=run_stage, state=StateEnum.Invalid)
            return False

        telemetry = parse_telemetry_json(telemetry_path)
        if result.returncode == 2:
            logger.error(
                "ecc-placeopt CLI/argument error for step %s (%s): fatal_log_line=%r",
                step.name,
                _termination_reason(result.returncode),
                _first_fatal_log_line(log_path),
            )
            subflow.update_step(step_name=run_stage, state=StateEnum.Invalid)
            return False

        if result.returncode != 0:
            logger.error(
                "ecc-placeopt failed for step %s: %s, failure_reason=%r, fatal_log_line=%r",
                step.name,
                _termination_reason(result.returncode),
                telemetry.failure_reason if telemetry else "",
                _first_fatal_log_line(log_path),
            )
            subflow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
            return False

        if telemetry is not None and not telemetry.succeeded:
            logger.error(
                "ecc-placeopt telemetry reported failure for step %s: %s",
                step.name,
                telemetry.failure_reason or "incomplete run",
            )
            subflow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
            return False

        skipped_macro = spec.mode == "macro_placement" and _macro_placement_skipped(step)
        if not skipped_macro:
            if not staging_def.is_file():
                logger.error("ecc-placeopt exited 0 but did not write DEF %s", staging_def)
                subflow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
                return False
            if spec.writes_verilog and not staging_verilog.is_file():
                logger.error("ecc-placeopt exited 0 but did not write Verilog %s", staging_verilog)
                subflow.update_step(step_name=run_stage, state=StateEnum.Imcomplete)
                return False

        subflow.update_step(step_name=run_stage, state=StateEnum.Success)
        subflow.update_step(step_name=save_stage, state=StateEnum.Ongoing)

        try:
            snapshot_def = prepared_def if skipped_macro else staging_def
            if not _export_geometry_snapshot(workspace, step, snapshot_def):
                _delete_published_outputs(step)
                subflow.update_step(step_name=save_stage, state=StateEnum.Imcomplete)
                return False
            if not skipped_macro:
                _publish_artifact(staging_def, output_def)
                if spec.writes_verilog and output_verilog is not None:
                    _publish_artifact(staging_verilog, output_verilog)
                elif (
                    not spec.writes_verilog
                    and step.output.verilog is not None
                    and step.input.verilog is not None
                    and os.path.isfile(step.input.verilog)
                ):
                    _publish_input_copy(Path(step.input.verilog), Path(step.output.verilog))
            else:
                if step.input.def_ is not None and os.path.isfile(step.input.def_):
                    _publish_input_copy(Path(step.input.def_), output_def)
                if (
                    step.output.verilog is not None
                    and step.input.verilog is not None
                    and os.path.isfile(step.input.verilog)
                ):
                    _publish_input_copy(Path(step.input.verilog), Path(step.output.verilog))
            build_step_metrics(workspace, step)
        except Exception:
            logger.exception("Failed to publish ecc-placeopt outputs for step %s", step.name)
            _delete_published_outputs(step)
            subflow.update_step(step_name=save_stage, state=StateEnum.Imcomplete)
            return False
    finally:
        if created_temp_input and prepared_def is not None:
            _delete_path(prepared_def)

    subflow.update_step(step_name=save_stage, state=StateEnum.Success)
    return True
