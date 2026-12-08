import importlib
import importlib.util
import json
import logging
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from chipcompiler.data import EccOutput, EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context
from chipcompiler.tools.ecc_dreamplace.runner import legalize_layout, refine_layout_timing_dp
from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist as is_dreamplace_exist
from chipcompiler.utility import json_read
from chipcompiler.utility.path import MissingPathError, require_path

from .builder import (
    _gr_engine,
    _setup_polish_enabled,
    build_hold_config,
    build_midplace_sizer_scripts,
    build_setup_polish_config,
    min_corner_libs,
    set_cmd_gr_guide,
    sizer_setup_staging_def,
    sizer_setup_staging_verilog,
    sizer_staging_def,
    sizer_staging_verilog,
)
from .subflow import SizerSubFlow, SizerSubFlowEnum
from .utility import get_sizer_command, is_eda_exist, is_sizer_runtime_exist

logger = logging.getLogger(__name__)


def _post_setup_timing_dp_enabled(workspace: Workspace) -> bool:
    sizer_config = workspace.config.get("sizer")
    if not sizer_config or not Path(sizer_config).is_file():
        return False
    config = json_read(sizer_config)
    return bool(config.get("post_setup_timing_dp", False))


def _ecc_gr_worker(
    db_cfg_path: str,
    rt_cfg_arg: str,
    rt_overrides: dict[str, str],
    work_dir: str,
    log_path: str,
) -> None:
    """Child-process entry point for ECC 3D early global routing.

    Runs via ``multiprocessing`` spawn rather than ``sys.executable -c`` so
    both standard Python environments and frozen PyInstaller bundles work.
    """
    os.chdir(work_dir)
    os.environ.setdefault("ECC_LOGGER_THROW_ON_ERROR", "1")
    with open(log_path, "wb") as lf:
        os.dup2(lf.fileno(), 1)
        os.dup2(lf.fileno(), 2)
    ecc_py = importlib.import_module("ecc_tools_bin.ecc_py")
    db_cfg = json.loads(Path(db_cfg_path).read_text(encoding="utf-8"))
    ecc_py.db_init(db_cfg_path)
    lefs = [db_cfg["INPUT"]["tech_lef_path"], *list(db_cfg["INPUT"].get("lef_paths", []))]
    ecc_py.lef_init(lefs)
    ecc_py.def_init(db_cfg["INPUT"]["def_path"])
    ecc_py.init_rt(config=rt_cfg_arg or None, config_dict=rt_overrides)
    ecc_py.run_ert(config_dict={"-stage": "egr3D", "-resolve_congestion": "high"})
    ecc_py.destroy_rt()


def _run_ecc_gr_guide(
    workspace: Workspace,
    step: EccStep,
    *,
    input_def: Path | str | None,
    output_dir: str | Path,
    tag: str,
) -> Path | None:
    """Run ECC 3D early global routing (~5s) to emit a route.guide for Sizer.

    Runs in an isolated spawned child process so native iRT/iDB global state
    does not leak into the parent flow worker and frozen PyInstaller binaries
    work without invoking ``sys.executable -c``. Falls back cleanly to None
    (OpenROAD internal GR) if ecc_tools_bin or required configs are absent.
    """
    if not input_def or not Path(input_def).is_file():
        return None
    db_cfg_src = workspace.config.get("db")
    rt_cfg_src = workspace.config.get("routing")
    if not db_cfg_src or not Path(db_cfg_src).is_file():
        return None
    if "ecc_tools_bin" not in sys.modules:
        try:
            if importlib.util.find_spec("ecc_tools_bin") is None:
                return None
        except Exception:
            return None

    gr_root = Path(output_dir) / f"ecc_gr_{tag}"
    temp_dir = gr_root / "temp"
    db_out_dir = gr_root / "db_out"
    temp_dir.mkdir(parents=True, exist_ok=True)
    db_out_dir.mkdir(parents=True, exist_ok=True)

    db_cfg = json_read(db_cfg_src)
    db_cfg.setdefault("INPUT", {})["def_path"] = str(Path(input_def).resolve())
    db_cfg.setdefault("OUTPUT", {})["output_dir_path"] = str(db_out_dir.resolve())
    db_cfg_path = gr_root / "db_ecc.json"
    db_cfg_path.write_text(json.dumps(db_cfg, indent=2), encoding="utf-8")

    rt_cfg_arg = (
        str(Path(rt_cfg_src).resolve()) if rt_cfg_src and Path(rt_cfg_src).is_file() else ""
    )
    bottom_layer = str(getattr(workspace.pdk, "bottom_layer", "") or "")
    top_layer = str(getattr(workspace.pdk, "top_layer", "") or "")
    threads = str(max(1, min(8, os.cpu_count() or 4)))
    rt_overrides = {
        "-temp_directory_path": str(temp_dir.resolve()),
        "-output_inter_result": "1",
        "-thread_number": threads,
    }
    if bottom_layer:
        rt_overrides["-bottom_routing_layer"] = bottom_layer
    if top_layer:
        rt_overrides["-top_routing_layer"] = top_layer

    gr_log = gr_root / "ecc_gr.log"
    exit_code: int | None = None
    try:
        ctx = multiprocessing.get_context("spawn")
        proc = ctx.Process(
            target=_ecc_gr_worker,
            args=(str(db_cfg_path), rt_cfg_arg, rt_overrides, str(gr_root), str(gr_log)),
        )
        proc.start()
        proc.join(timeout=300)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=10)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=5)
            logger.warning(
                "ECC GR guide (%s) timed out for %s; falling back to OpenROAD GR",
                tag,
                step.name,
            )
            return None
        exit_code = proc.exitcode
    except Exception as exc:
        logger.warning(
            "ECC GR guide (%s) failed for %s: %s; falling back to OpenROAD GR",
            tag,
            step.name,
            exc,
        )
        return None

    guide_path = temp_dir / "early_router" / "route.guide"
    if exit_code != 0 or not guide_path.is_file() or guide_path.stat().st_size == 0:
        logger.warning(
            "ECC GR guide (%s) returned rc=%s (present=%s) for %s; falling back to OpenROAD GR",
            tag,
            exit_code,
            guide_path.is_file(),
            step.name,
        )
        return None
    logger.info("Generated ECC 3D GR guide (%s) for %s: %s", tag, step.name, guide_path)
    return guide_path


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


def run_midplace_sizer(
    workspace: Workspace,
    step: EccStep,
    *,
    workdir: Path,
    input_def: Path,
    input_verilog: Path | None,
    output_def: Path,
    output_verilog: Path,
    resyn_enable: bool = True,
    resyn_force: bool = False,
    resyn_max_util: float = 0.92,
    resyn_max_util_delta: float = 0.12,
    resyn_area_weight: float = 1.5,
) -> bool:
    """Invoke Sizer in ``-midplace`` mode on an unlegalized coarse-GP snapshot."""
    if not is_eda_exist() or not is_sizer_runtime_exist():
        logger.error("Sizer tools not available for midplace pass of %s", step.name)
        return False

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    output_def = Path(output_def)
    output_verilog = Path(output_verilog)
    output_def.parent.mkdir(parents=True, exist_ok=True)
    output_verilog.parent.mkdir(parents=True, exist_ok=True)
    _delete_path(output_def)
    _delete_path(output_verilog)

    prepare_timing_context(workspace, step)
    env_path, cmd_path = build_midplace_sizer_scripts(
        workspace,
        step,
        workdir=workdir,
        input_def=input_def,
        input_verilog=input_verilog,
        output_def=output_def,
        output_verilog=output_verilog,
        resyn_enable=resyn_enable,
        resyn_force=resyn_force,
        resyn_max_util=resyn_max_util,
        resyn_max_util_delta=resyn_max_util_delta,
        resyn_area_weight=resyn_area_weight,
    )
    log_path = workdir / "midplace_sizer.log"
    with log_path.open("w", encoding="utf-8") as log_file:
        result = subprocess.run(
            get_sizer_command() + ["-env", str(env_path), "-f", str(cmd_path)],
            cwd=str(workdir),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if result.returncode != 0 or not output_def.is_file() or not output_verilog.is_file():
        logger.error(
            "Midplace Sizer failed for step %s: %s, outputs present=(%s,%s), fatal_log_line=%r",
            step.name,
            _termination_reason(result.returncode),
            output_def.is_file(),
            output_verilog.is_file(),
            _first_fatal_log_line(log_path),
        )
        return False
    return True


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

    prepare_timing_context(workspace, step)
    from chipcompiler.replay.capture import capture_step_database

    capture_step_database(workspace, step)
    use_ecc_gr = not is_preplace and _gr_engine(workspace) == "ecc"
    if use_ecc_gr:
        setup_guide = _run_ecc_gr_guide(
            workspace, step, input_def=step.input.def_, output_dir=output_dir, tag="setup"
        )
        set_cmd_gr_guide(cmd_path, setup_guide)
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
        except (OSError, MissingPathError):
            logger.exception("Failed to publish preplace outputs for %s", step.name)
            _delete_published_outputs(step)
            sub_flow.update_step(step_name=save_data_step, state=StateEnum.Imcomplete)
            return False
        finally:
            _delete_staging_outputs(step)
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Success)
        from chipcompiler.replay.capture import capture_step_database

        capture_step_database(workspace, step, final=True)
        return True

    if use_ecc_gr and _setup_polish_enabled(workspace):
        shutil.copy2(sizer_staging_def(step), sizer_setup_staging_def(step))
        shutil.copy2(sizer_staging_verilog(step), sizer_setup_staging_verilog(step))
        polish_guide = _run_ecc_gr_guide(
            workspace,
            step,
            input_def=sizer_setup_staging_def(step),
            output_dir=output_dir,
            tag="polish",
        )
        if polish_guide is not None:
            polish_env, polish_cmd = build_setup_polish_config(
                workspace, step, gr_guide=polish_guide
            )
            _delete_path(sizer_staging_def(step))
            _delete_path(sizer_staging_verilog(step))
            if not _run_sizer_pass(
                polish_env,
                polish_cmd,
                step=step,
                output_dir=output_dir,
                log_path=log_path,
                label="Sizer post-GR setup polish",
            ):
                sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Imcomplete)
                return False
            logger.info("Sizer post-GR setup polish completed for step %s", step.name)

    hold_libs = min_corner_libs(workspace)
    post_setup_dp = _post_setup_timing_dp_enabled(workspace)
    if hold_libs:
        shutil.copy2(sizer_staging_verilog(step), sizer_setup_staging_verilog(step))
        if post_setup_dp:
            if not refine_layout_timing_dp(
                workspace,
                step,
                sizer_staging_def(step),
                sizer_staging_verilog(step),
                output_def=sizer_setup_staging_def(step),
            ):
                sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Success)
                sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Imcomplete)
                return False
        else:
            shutil.copy2(sizer_staging_def(step), sizer_setup_staging_def(step))
        hold_guide = (
            _run_ecc_gr_guide(
                workspace,
                step,
                input_def=sizer_setup_staging_def(step),
                output_dir=output_dir,
                tag="hold",
            )
            if use_ecc_gr
            else None
        )
        build_hold_config(workspace, step, hold_libs, gr_guide=hold_guide)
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
        timing_driven_dp=post_setup_dp and not bool(hold_libs),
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
