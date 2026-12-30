"""Public ECC step entry point with the standard worker operations."""

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace

from .execution import antenna
from .execution.antenna import antenna_check_metrics as antenna_check_metrics
from .execution.antenna import antenna_coverage as antenna_coverage
from .execution.antenna import antenna_diagnostics as antenna_diagnostics
from .execution.antenna import read_antenna_check as read_antenna_check
from .execution.antenna import read_antenna_repair as read_antenna_repair
from .execution.antenna import repair_antennas as repair_antennas
from .execution.antenna import unverified_antenna_zero as unverified_antenna_zero
from .module import ECCToolsModule
from .runner import _operations


def run_antenna_check(
    workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None
) -> bool:
    return antenna.run_antenna_check(workspace, step, ecc_module, ops=_operations())
