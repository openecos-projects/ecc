import logging
import os
import shutil
import signal
import subprocess
import zlib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from chipcompiler.data import EccOutput, EccStep, StateEnum, StepEnum, Workspace
from chipcompiler.data.workspace.sdc import is_generated_sdc
from chipcompiler.data.workspace.sdc_inputs import SdcInputs
from chipcompiler.tools.ecc import runner as ecc_runner
from chipcompiler.tools.ecc.snapshot import save_eccdb_snapshot
from chipcompiler.tools.ecc.timing_constraints import prepare_timing_context
from chipcompiler.tools.ecc_dreamplace.runner import legalize_layout, refine_layout_timing_dp
from chipcompiler.tools.ecc_dreamplace.utility import is_eda_exist as is_dreamplace_exist
from chipcompiler.utility.compressed_io import move_file_atomic
from chipcompiler.utility.path import MissingPathError, require_path

from .builder import (
    _cmd_text,
    build_hold_config,
    build_post_dp_config,
    min_corner_libs,
    sizer_post_dp_cmd,
    sizer_pre_dp_staging_def,
    sizer_pre_dp_staging_verilog,
    sizer_setup_staging_def,
    sizer_setup_staging_verilog,
    sizer_staging_def,
    sizer_staging_verilog,
)
from .measurements import (
    OpenStaDrvSummary,
    SizerReports,
    parse_dual_corner_slack,
    parse_opensta_drv_summary,
)
from .net_order import order_sizer_nets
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
    # Normalize only fresh Sizer output, before any DP or hold retry can
    # consume it. This keeps the same declaration order in DEF and EDB.
    if step.output.db and Path(step.output.db).suffix == ".edb":
        try:
            order_sizer_nets(sizer_staging_def(step))
        except (OSError, EOFError, zlib.error):
            logger.exception("Cannot normalize %s output for %s", label, step.name)
            _delete_pass_outputs(step)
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


def _delete_pass_outputs(step: EccStep) -> None:
    _delete_path(sizer_staging_def(step))
    _delete_path(sizer_staging_verilog(step))


def _delete_staging_outputs(step: EccStep) -> None:
    _delete_pass_outputs(step)
    _delete_path(sizer_pre_dp_staging_def(step))
    _delete_path(sizer_pre_dp_staging_verilog(step))
    _delete_path(sizer_setup_staging_def(step))
    _delete_path(sizer_setup_staging_verilog(step))


def _needs_post_dp_drv_repair(
    before_dp: OpenStaDrvSummary | None, after_dp: OpenStaDrvSummary | None
) -> bool:
    if after_dp is None:
        return False
    before_slew = before_dp.max_slew_violations if before_dp is not None else 0
    before_cap = before_dp.max_cap_violations if before_dp is not None else 0
    if after_dp.max_slew_violations > before_slew or after_dp.max_cap_violations > before_cap:
        return True
    # A large loss of slew margin near zero can become a violation at WCL_m40.
    return (
        before_dp is not None
        and after_dp.worst_slew_slack < 0.05
        and after_dp.worst_slew_slack < before_dp.worst_slew_slack - 0.03
    )


def _try_pre_dp_hold(
    reports: SizerReports,
    before_dp: OpenStaDrvSummary | None,
    run_hold: Callable[[], bool],
) -> None:
    """Retry once before DP if placement left hold paths too short to repair."""
    step = reports.step
    log_path = step.log.file or ""
    post_dp_slack = parse_dual_corner_slack(log_path, start_offset=reports.log_offset)
    if post_dp_slack is None or post_dp_slack.min_hold_wns >= 0:
        return
    pre_def = sizer_pre_dp_staging_def(step)
    pre_verilog = sizer_pre_dp_staging_verilog(step)
    if not pre_def.is_file() or not pre_verilog.is_file():
        return

    logger.warning("Sizer post-DP hold still open, retrying pre-DP: %s", post_dp_slack)
    post_dp_log_before = reports.log_before
    backups: dict[Path, Path] = {}
    keep_pre_dp = False
    try:
        for output in (sizer_staging_def(step), sizer_staging_verilog(step)):
            backups[output] = output.replace(output.with_name(output.name + ".bak"))
        shutil.copy2(pre_def, sizer_setup_staging_def(step))
        shutil.copy2(pre_verilog, sizer_setup_staging_verilog(step))
        if not run_hold():
            return
        pre_dp_slack = parse_dual_corner_slack(log_path, start_offset=reports.log_offset)
        pre_dp_drv = parse_opensta_drv_summary(
            log_path, start_offset=reports.log_offset, section="Initial"
        )
        keep_pre_dp = (
            pre_dp_slack is not None
            and pre_dp_slack.min_hold_wns > post_dp_slack.min_hold_wns
            and not (post_dp_slack.typ_setup_wns >= 0 and pre_dp_slack.typ_setup_wns < 0)
            and not _needs_post_dp_drv_repair(before_dp, pre_dp_drv)
        )
    finally:
        if not keep_pre_dp:
            # The rejected retry can also have logged a hold buffer count.
            reports.log_end = reports.log_offset
            reports.log_before = post_dp_log_before
        for output, backup in backups.items():
            if keep_pre_dp:
                backup.unlink()
            else:
                backup.replace(output)


def _run_hold_with_drv_recovery(
    workspace: Workspace, step: EccStep, reports: SizerReports, before_dp: OpenStaDrvSummary | None
) -> bool:
    log_path = step.log.file or ""

    def run_hold() -> bool:
        _delete_pass_outputs(step)
        reports.mark_hold_start()
        return _run_sizer_pass(
            step.script.sizer_hold_env or "",
            step.script.sizer_hold_cmd or "",
            step=step,
            output_dir=reports.directory,
            log_path=log_path,
            label="Sizer FF hold repair",
        )

    if not run_hold():
        return False
    after_dp = parse_opensta_drv_summary(
        log_path, start_offset=reports.log_offset, section="Initial"
    )
    if _needs_post_dp_drv_repair(before_dp, after_dp):
        logger.warning(
            "Sizer post-DP DRV regression: before_dp=%s after_dp=%s", before_dp, after_dp
        )
        post_dp_cmd = build_post_dp_config(workspace, step)
        # Discard the first hold result and repair the refined setup inputs exactly once.
        _delete_pass_outputs(step)
        if not _run_sizer_pass(
            step.script.sizer_env or "",
            post_dp_cmd,
            step=step,
            output_dir=reports.directory,
            log_path=log_path,
            label="Sizer post-DP DRV repair",
        ):
            return False
        reports.collect_slew(update_before=False)
        shutil.copy2(sizer_staging_def(step), sizer_setup_staging_def(step))
        shutil.copy2(sizer_staging_verilog(step), sizer_setup_staging_verilog(step))
        if not run_hold():
            return False

    _try_pre_dp_hold(reports, before_dp, run_hold)
    return True


def _can_rename_output_nets(workspace: Workspace) -> bool:
    # Primary clocks and built-in constraints target ports/pins. Arbitrary
    # Tcl in a legacy SDC or custom snippets can address physical net names.
    if workspace.pdk.sdc is not None and not is_generated_sdc(workspace.pdk.sdc):
        return False
    return not SdcInputs.from_parameters(workspace.parameters.data).has_custom_tcl


@contextmanager
def _sizer_database(workspace: Workspace, step: EccStep, error: str):
    """Keep each Sizer handoff database local to its worker and close it on failure."""
    module = ecc_runner.create_db_engine(workspace, step)
    if module is None:
        raise RuntimeError(error)
    try:
        yield module
    finally:
        module.close()


def _timing_dp_verilog(workspace: Workspace, step: EccStep) -> Path | None:
    """Select the timing view of the flat Sizer output for detailed placement."""
    staged = sizer_staging_verilog(step)
    bundle = step.input.db
    if not bundle or Path(bundle).suffix != ".edb":
        return staged

    # Sizer can split outputs even when their names were valid before
    # optimization. Repair any new collision only in the timing hierarchy.
    # DP and custom SDC still address the original physical DEF nets.
    inputs = replace(step.input, db=None, def_=sizer_staging_def(step), verilog=None)
    with _sizer_database(workspace, replace(step, input=inputs), "Cannot load Sizer DEF") as module:
        aliases = module.eccdb_database.netlist.rename_detached_output_nets()
        if not aliases:
            return staged
        if not _can_rename_output_nets(workspace):
            # A flat Verilog port would shadow its namesake physical wire.
            # Resolve custom constraints on the same DEF nets as Sizer.
            return None
        hierarchy = staged.with_name("sizer_timing.v.gz")
        hierarchy.unlink(missing_ok=True)
        if not module.verilog_save(hierarchy) or not hierarchy.is_file():
            raise RuntimeError("Cannot export Sizer timing hierarchy")
        logger.info("Separated %d output nets in the Sizer timing hierarchy", len(aliases))
        return hierarchy


def _prepare_sizer_inputs(
    workspace: Workspace, step: EccStep, output_dir: Path, cmd_path: Path
) -> None:
    """Materialize paired inputs from a private copy of the upstream snapshot."""
    bundle = step.input.db
    has_def = bool(step.input.def_ and Path(step.input.def_).is_file())
    can_rename = step.name != StepEnum.PREPLACE.value and _can_rename_output_nets(workspace)
    if (
        not bundle
        or Path(bundle).suffix != ".edb"
        or not Path(bundle).is_file()
        or (has_def and not can_rename)
    ):
        prepare_timing_context(workspace, step)
        return

    with _sizer_database(workspace, step, "Cannot materialize ECC Sizer inputs") as module:
        prepare_timing_context(workspace, step, module)
        # Leave intact multi-output nets alone. Reserving aliases for
        # them changes subsequent wire names and can alter routing order.
        renamed = can_rename and module.eccdb_database.netlist.rename_detached_output_nets()
        if has_def and not renamed:
            return
        definition = output_dir / "input.def"
        module.def_save(definition)
        verilog = step.input.verilog
        if renamed:
            verilog = output_dir / "input.v.gz"
            module.verilog_save(verilog)
            logger.info("Separated %d detached output nets for Sizer", len(renamed))
        inputs = replace(step.input, def_=definition, verilog=verilog)
        cmd_path.write_text(_cmd_text(workspace, replace(step, input=inputs)), encoding="utf-8")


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
    if not is_preplace and step.script.dir is not None:
        sizer_post_dp_cmd(step).unlink(missing_ok=True)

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

    _prepare_sizer_inputs(workspace, step, Path(output_dir), Path(cmd_path))
    from chipcompiler.replay.capture import capture_step_database

    capture_step_database(workspace, step)
    reports = SizerReports(step, Path(output_dir))
    setup_log_offset = reports.log_offset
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

    reports.collect_slew()
    if is_preplace:
        sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Success)
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Ongoing)
        try:
            move_file_atomic(
                sizer_staging_def(step), require_path(step.output.def_, "sizer output DEF")
            )
            move_file_atomic(
                sizer_staging_verilog(step),
                require_path(step.output.verilog, "sizer output verilog"),
            )
            if step.output.db and Path(step.output.db).suffix == ".edb":
                result_step = replace(
                    step, input=replace(step.input, def_=step.output.def_, db=None)
                )
                with _sizer_database(
                    workspace, result_step, "Could not open preplace output"
                ) as module:
                    if not save_eccdb_snapshot(workspace, step, module):
                        raise RuntimeError("Could not publish preplace snapshot")
        except Exception:
            logger.exception("Failed to publish preplace outputs for %s", step.name)
            sub_flow.update_step(step_name=save_data_step, state=StateEnum.Imcomplete)
            _delete_published_outputs(step)
            return False
        finally:
            _delete_staging_outputs(step)
        sub_flow.update_step(step_name=save_data_step, state=StateEnum.Success)
        from chipcompiler.replay.capture import capture_step_database

        reports.publish()
        capture_step_database(workspace, step, final=True)
        return True

    timing_verilog = _timing_dp_verilog(workspace, step)
    hold_libs = min_corner_libs(workspace)
    if hold_libs:
        before_dp = parse_opensta_drv_summary(
            log_path, start_offset=setup_log_offset, section="Final"
        )
        build_hold_config(workspace, step, hold_libs)
        shutil.copy2(sizer_staging_def(step), sizer_pre_dp_staging_def(step))
        shutil.copy2(sizer_staging_verilog(step), sizer_pre_dp_staging_verilog(step))
        shutil.copy2(sizer_staging_verilog(step), sizer_setup_staging_verilog(step))
        if not refine_layout_timing_dp(
            workspace,
            step,
            sizer_staging_def(step),
            timing_verilog,
            output_def=sizer_setup_staging_def(step),
        ):
            sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Success)
            sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Imcomplete)
            return False
        if not _run_hold_with_drv_recovery(workspace, step, reports, before_dp):
            sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Imcomplete)
            return False
        logger.info("Sizer FF hold repair completed for step %s", step.name)

    sub_flow.update_step(step_name=run_sizer_step, state=StateEnum.Success)
    sub_flow.update_step(step_name=run_legalization_step, state=StateEnum.Ongoing)

    ecc = legalize_layout(
        workspace,
        step,
        sizer_staging_def(step),
        sizer_staging_verilog(step) if hold_libs else timing_verilog,
        timing_driven_dp=not bool(hold_libs),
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

        reports.collect_hold()
        reports.publish()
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
