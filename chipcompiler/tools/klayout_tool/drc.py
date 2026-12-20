"""Post-harden full-mask GDS DRC and GDS antenna checks via KLayout batch."""

from chipcompiler.data.types import SkippableStepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.klayout_tool.rule_check import run_rule_check
from chipcompiler.tools.klayout_tool.step_io import (
    bool_option,
    pdk_file,
    positive_int_option,
    step_options,
)

_DEFAULT_TIMEOUT_S = 3600


def run_gds_drc(workspace: Workspace, step: EccStep) -> bool:
    """Run full-mask GDS DRC with ``workspace.pdk.klayout_drc_deck``; raises on failure."""
    options = step_options(workspace, SkippableStepEnum.GDS_DRC.value)
    rd_vars = {
        key: "true" if bool_option(options, key, default=True) else "false"
        for key in ("feol", "beol", "offgrid")
    }
    run_rule_check(
        workspace,
        step,
        title="Full-Mask GDS DRC Summary",
        deck=pdk_file(workspace, "klayout_drc_deck"),
        rd_vars=rd_vars,
        timeout_s=positive_int_option(options, "timeout_s", default=_DEFAULT_TIMEOUT_S),
    )
    return True


def run_gds_antenna(workspace: Workspace, step: EccStep) -> bool:
    """Run the antenna check with ``workspace.pdk.klayout_antenna_deck``; raises on failure."""
    options = step_options(workspace, SkippableStepEnum.GDS_ANTENNA.value)
    run_rule_check(
        workspace,
        step,
        title="GDS Antenna Check Summary",
        deck=pdk_file(workspace, "klayout_antenna_deck"),
        rd_vars={},
        timeout_s=positive_int_option(options, "timeout_s", default=_DEFAULT_TIMEOUT_S),
    )
    return True
