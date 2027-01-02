"""Execute a complete STA plan before committing scenario facts and metrics."""

from collections.abc import Callable

from chipcompiler.data.artifacts.names import STA_QOR_SUMMARY_FILENAME
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.corner_runner import check_cancelled, serial_corners
from chipcompiler.tools.ecc.lifecycle import finalize_save_stage
from chipcompiler.tools.ecc.measurements.artifacts import save_step_feature_facts
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.sta_artifacts import (
    record_sta_published_corners,
    sta_signoff_item_corners,
)
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum

from . import parallel
from .frequency import normalize_sta_qor_summary, resolve_corner_clock_periods
from .operations import StepOperations


def run_prepared_sta(
    workspace: Workspace,
    step: EccStep,
    ecc_module: ECCToolsModule,
    signoff_items: list[dict] | None = None,
    workers: int = 1,
    *,
    ops: StepOperations,
    collect_sta_signoff_items: Callable[[Workspace, EccStep], list[dict]],
    _workspace_sta_config_path: Callable[[Workspace], str | None],
) -> bool:
    sub_flow = ops.subflow(workspace=workspace, workspace_step=step)
    sub_flow.update_step(step_name=EccSubFlowEnum.load_data.value, state=StateEnum.Success)

    # The parallel entry point registers its plan before loading the parent DB.
    if signoff_items is None:
        signoff_items = collect_sta_signoff_items(workspace, step)
        record_sta_published_corners(step, sta_signoff_item_corners(signoff_items))
    jobs = parallel.prepare_sta_jobs(
        workspace, step, ecc_module, signoff_items, _workspace_sta_config_path(workspace)
    )
    if not jobs:
        sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Incomplete)
        return False

    if workers > 1:
        parallel.run_staged_sta(workspace, step, jobs, workers)
    else:
        for job in serial_corners(jobs, lambda: check_cancelled(workspace)):
            parallel.run_timing_corner(ecc_module, job)

    # Both runners have published every corner. Normalize before saving facts or metrics.
    scenarios: dict[str, str] = {}
    for job in jobs:
        summary = job.feature_dir / STA_QOR_SUMMARY_FILENAME
        if summary.is_file():
            periods = resolve_corner_clock_periods(
                workspace,
                job.sdc_path,
                job.corner_name,
                has_io_cells=job.has_io_cells,
                liberty_files=job.liberty_key,
            )
            normalize_sta_qor_summary(summary, job.corner, periods)
        try:
            scenarios[job.corner] = job.sdc_path.relative_to(workspace.directory).as_posix()
        except ValueError:
            scenarios[job.corner] = str(job.sdc_path)
        workspace.logger.info(
            "STA artifacts for %s saved to report=%s feature=%s",
            job.corner,
            job.report_dir,
            job.feature_dir,
        )

    sub_flow.update_step(step_name=EccSubFlowEnum.run_sta.value, state=StateEnum.Success)
    result = ops.save_data(
        workspace=workspace,
        step=step,
        ecc_module=ecc_module,
        feature_step=False,
    )
    if result and getattr(step.feature, "step", None):
        result = save_step_feature_facts(step, "constraints", {"scenarios": scenarios})
    return finalize_save_stage(
        sub_flow,
        saved=result,
        on_saved=lambda: ops.run_analysis(workspace=workspace, step=step, subflow=sub_flow),
    )
