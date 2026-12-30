"""Publish the physical design, its EccDB bundle and step reports."""

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import json_read

from ..artifact_reuse import save_design_files
from ..layout_parameters import persist_layout_parameters
from ..module import EccModule
from ..snapshot import save_eccdb_snapshot


def save_data(
    workspace: Workspace,
    step: EccStep,
    ecc_module: EccModule,
    *,
    feature_step: bool = True,
    reuse_inputs: bool = False,
) -> bool:
    if not write_data(
        workspace, step, ecc_module, reuse_inputs=reuse_inputs, feature_step=feature_step
    ):
        return False

    return persist_layout_parameters(workspace, step, json_read(step.feature.db or ""))


def write_data(
    workspace: Workspace,
    step: EccStep,
    module: EccModule,
    *,
    reuse_inputs: bool,
    feature_step: bool,
) -> bool:
    from chipcompiler.replay.capture import capture_native

    if failed := save_design_files(step, module, reuse_inputs=reuse_inputs):
        workspace.logger.error(f"Failed to write {failed} for %s", step.name)
        return False
    capture_native(module, final=True)
    if not save_eccdb_snapshot(workspace, step, module, reuse_inputs=reuse_inputs):
        return False
    if module.feature_sammry(json_path=step.feature.db or "") is False:
        workspace.logger.error("Failed to write database feature summary for %s", step.name)
        return False
    if (
        feature_step
        and module.feature_step(step=step.name, json_path=step.feature.step or "") is False
    ):
        workspace.logger.error("Failed to write step feature for %s", step.name)
        return False
    if module.report_summary(path=step.report.db or "") is False:
        workspace.logger.error("Failed to write database report for %s", step.name)
        return False
    return True
