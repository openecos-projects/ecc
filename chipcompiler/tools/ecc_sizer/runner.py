import logging
import os
import shutil
import signal
import subprocess
from dataclasses import replace
from pathlib import Path

from chipcompiler.data import EccOutput, EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context
from chipcompiler.tools.ecc_dreamplace.runner import legalize_layout
from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist as is_dreamplace_exist
from chipcompiler.utility.path import MissingPathError, require_path

from .builder import (
    _cmd_text,
    build_hold_config,
    min_corner_libs,
    sizer_setup_staging_def,
    sizer_setup_staging_verilog,
    sizer_staging_def,
    sizer_staging_verilog,
)
from .subflow import SizerSubFlow, SizerSubFlowEnum
from .utility import get_sizer_command, is_eda_exist, is_sizer_runtime_exist

logger = logging.getLogger(__name__)


def _has_staging_outputs(step: EccStep) -> bool:
    return os.path.exists(sizer_staging_def(step)) and os.path.exists(sizer_staging_verilog(step))


# Native crash banners glibc/libstdc++ write to the inherited stderr before
# aborting (e.g. "*** buffer overflow detected ***: terminated"). A kill or
# timeout prints no such line, so the banner separates tool crashes from
# external termination.
_FATAL_LOG_MARKERS = (
    "*** ",
    "terminate called after throwing",
)


def _termination_reason(returncode: int) -> str:
    """Classify a native exit status as a fatal signal or a tool exit code."""
    if returncode >= 0:
        return f"exit_code={returncode}"
    signum = -returncode
    try:
        signame = signal.Signals(signum).name
    except ValueError:
        signame = "UNKNOWN"
    return f"signal={signame}({signum})"


def _first_fatal_log_line(log_path: str | Path) -> str:
    """The first native fatal banner in the step log, or an empty string."""
    try:
        with open(log_path, errors="replace") as log_file:
            for line in log_file:
                stripped = line.strip()
                if stripped.startswith(_FATAL_LOG_MARKERS):
                    return stripped
    except OSError:
        pass
    return ""


def _run_sizer_pass(
    env_path: str | Path,
    cmd_path: str | Path,
    *,
    step: EccStep,
    output_dir: str | Path,
    log_path: str | Path,
    label: str,
) -> bool:
    """Run one Sizer pass and require it to produce fresh staging outputs."""
    from chipcompiler.replay.capture import anchor_native_capture

    anchor_native_capture()
    result = subprocess.run(
        get_sizer_command() + ["-env", str(env_path), "-f", str(cmd_path)],
        cwd=str(output_dir),
        stdout=None,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode != 0 or not _has_staging_outputs(step):
        logger.error(
            "%s failed for step %s: %s, staging present=%s, fatal_log_line=%r",
            label,
            step.name,
            _termination_reason(result.returncode),
            _has_staging_outputs(step),
            _first_fatal_log_line(log_path),
        )
        return False
    return True


def _published_paths(step: EccStep) -> list[Path]:
    output = step.output
    if not isinstance(output, EccOutput):
        return []

    candidates = [
        output.def_,
        output.verilog,
        output.gds,
        output.db,
        output.geometry,
        output.geometry_manifest,
        output.image,
        output.json,
        output.lef,
        output.lib,
        step.feature.db,
        step.feature.step,
        step.feature.map,
        step.report.db,
        step.report.step,
    ]
    return [Path(value) for value in candidates if value]


def _delete_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _delete_published_outputs(step: EccStep) -> None:
    errors: list[OSError] = []
    for path in _published_paths(step):
        try:
            if path == Path(step.output.geometry or "") and path.is_dir() and not path.is_symlink():
                # The current capture is created before tool execution. Output
                # cleanup must not delete its pointer, token or staging files.
                for child in path.iterdir():
                    if child.name != "replay":
                        _delete_path(child)
            else:
                _delete_path(path)
        except OSError as exc:
            logger.warning("Failed to delete Timing Opt artifact %s", path, exc_info=True)
            errors.append(exc)
    if errors:
        raise errors[0]


def _delete_staging_outputs(step: EccStep) -> None:
    for path in (
        sizer_staging_def(step),
        sizer_staging_verilog(step),
        sizer_setup_staging_def(step),
        sizer_setup_staging_verilog(step),
    ):
        _delete_path(path)


def run_step(
    workspace: Workspace,
    step: EccStep,
    ecc_module: object | None = None,
) -> bool:
    del ecc_module

    sub_flow = SizerSubFlow(workspace=workspace, workspace_step=step)
    is_preplace = step.name == StepEnum.PREPLACE.value
    run_sizer_step = (
        SizerSubFlowEnum.run_preplace.value if is_preplace else SizerSubFlowEnum.run_sizer.value
    )
    run_legalization_step = SizerSubFlowEnum.run_legalization.value
    save_data_step = SizerSubFlowEnum.save_data.value

    sub_flow.reset_stages()
    _delete_published_outputs(step)

    if not is_eda_exist() or not is_sizer_runtime_exist():
        logger.error("Sizer tools not available for step %s", step.name)
        sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Invalid)
        return False

    if not is_preplace and not is_dreamplace_exist():
        logger.error("DreamPlace tools not available for inner legalization of %s", step.name)
        sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Invalid)
        return False

    env_path = step.script.sizer_env or ""
    cmd_path = step.script.sizer_cmd or ""
    if not os.path.exists(env_path) or not os.path.exists(cmd_path):
        logger.error(
            "Sizer script paths missing for step %s: env=%s cmd=%s",
            step.name,
            env_path,
            cmd_path,
        )
        sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Invalid)
        return False

    output_dir = step.data.workdir_for(step.name) or ""
    os.makedirs(output_dir, exist_ok=True)
    log_path = step.log.file or ""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    try:
        output_def = require_path(step.output.def_, "sizer output DEF")
    except MissingPathError as exc:
        logger.error("Sizer output path is missing for %s: %s", step.name, exc)
        sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Imcomplete)
        return False
    os.makedirs(output_def.parent, exist_ok=True)
    _delete_staging_outputs(step)
    sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Ongoing)

    if not (step.input.def_ and Path(step.input.def_).is_file()):
        bundle = step.input.db
        if bundle and Path(bundle).suffix == ".edb" and Path(bundle).is_file():
            module = ecc_runner.create_db_engine(workspace, step)
            if module is None:
                raise RuntimeError("Cannot materialize ECC Sizer's input DEF")
            input_def = Path(output_dir) / "input.def"
            try:
                module.def_save(input_def)
            finally:
                module.close()
            materialized = replace(step, input=replace(step.input, def_=input_def))
            Path(cmd_path).write_text(_cmd_text(workspace, materialized), encoding="utf-8")

    prepare_timing_context(workspace, step)
    from chipcompiler.replay.capture import capture_step_database

    capture_step_database(workspace, step)
    if not _run_sizer_pass(
        env_path,
        cmd_path,
        step=step,
        output_dir=output_dir,
        log_path=log_path,
        label="Sizer",
    ):
        sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Imcomplete)
        return False

    if is_preplace:
        sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Success)
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Ongoing)
        try:
            shutil.copy2(
                sizer_staging_def(step), require_path(step.output.def_, "sizer output DEF")
            )
            shutil.copy2(
                sizer_staging_verilog(step),
                require_path(step.output.verilog, "sizer output verilog"),
            )
            if step.output.db and Path(step.output.db).suffix == ".edb":
                result_step = replace(
                    step, input=replace(step.input, def_=step.output.def_, db=None)
                )
                module = ecc_runner.create_db_engine(workspace, result_step)
                if module is None:
                    raise RuntimeError("Could not open preplace output")
                try:
                    if not save_eccdb_snapshot(workspace, step, module):
                        raise RuntimeError("Could not publish preplace snapshot")
                finally:
                    module.close()
        except Exception:
            logger.exception("Failed to publish preplace outputs for %s", step.name)
            sub_flow.update_step(step_name=save_data_step, state=StateEnum.Imcomplete)
            _delete_published_outputs(step)
            return False
        finally:
            _delete_staging_outputs(step)
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Success)
        from chipcompiler.replay.capture import capture_step_database

        capture_step_database(workspace, step, final=True)
        return True

    hold_libs = min_corner_libs(workspace)
    if hold_libs:
        build_hold_config(workspace, step, hold_libs)
        shutil.copy2(sizer_staging_def(step), sizer_setup_staging_def(step))
        shutil.copy2(sizer_staging_verilog(step), sizer_setup_staging_verilog(step))
        # Do not let the setup result satisfy the hold-pass output contract if
        # Sizer exits successfully without writing its requested outputs.
        _delete_path(sizer_staging_def(step))
        _delete_path(sizer_staging_verilog(step))
        if not _run_sizer_pass(
            step.script.sizer_hold_env or "",
            step.script.sizer_hold_cmd or "",
            step=step,
            output_dir=output_dir,
            log_path=log_path,
            label="Sizer FF hold repair",
        ):
            sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Imcomplete)
            return False
        logger.info("Sizer FF hold repair completed for step %s", step.name)

    sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Success)
    sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Ongoing)

    ecc = legalize_layout(
        workspace,
        step,
        sizer_staging_def(step),
        sizer_staging_verilog(step),
    )
    published = False
    try:
        if ecc is None:
            sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Imcomplete)
            return False

        sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Success)
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Ongoing)
        try:
            saved = ecc_runner.save_data(
                workspace=workspace,
                step=step,
                ecc_module=ecc,
                feature_step=False,
            )
        except Exception:
            logger.exception("Failed to publish Timing Opt outputs for %s", step.name)
            saved = False
        if not saved:
            sub_flow.update_step(step_name=save_data_step, state=StateEnum.Imcomplete)
            return False

        published = True
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Success)
        return True
    finally:
        try:
            if not published:
                _delete_published_outputs(step)
        finally:
            if ecc is not None:
                ecc.close()
