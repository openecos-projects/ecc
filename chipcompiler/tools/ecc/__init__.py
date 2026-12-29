from typing import TYPE_CHECKING

from chipcompiler.data.tool.config_reads import ECC_READS as STEP_CONFIG_READS
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace

from .builder import build_step, build_step_config, build_step_space
from .checklist import EccChecklist
from .metrics import build_step_metrics
from .module import ECCToolsModule
from .runner import create_db_engine
from .runner import run_step as _run_step
from .subflow import EccSubFlow, EccSubFlowEnum
from .utility import is_eda_exist

# ECCToolsPlot pulls in matplotlib through the utility plot helpers, so it is
# re-exported lazily via PEP 562 instead of at package import time.
_PLOT_EXPORTS = frozenset({"ECCToolsPlot"})

if TYPE_CHECKING:
    from .plot import ECCToolsPlot
else:
    # Hidden from type checkers so unknown attributes still fail statically.
    def __getattr__(name: str):
        if name in _PLOT_EXPORTS:
            from . import plot

            return getattr(plot, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(set(globals()) | _PLOT_EXPORTS)


def run_step(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    from chipcompiler.analysis.diagnostics.origin import reported_tool_error
    from chipcompiler.tools.ecc.inputs import check_native_inputs
    from chipcompiler.utility.tool_log import LogMark, read_log_lines

    mark = LogMark.take(step.log.file)
    ok = _run_step(workspace, step, ecc_module)
    if not ok:
        check_native_inputs(workspace, step)
        if step.name in {"post_floorplan", "rcx"} and (
            error := reported_tool_error(step.name, read_log_lines(step.log.file, mark) or [])
        ):
            raise error
    return ok


__all__ = [
    "STEP_CONFIG_READS",
    "is_eda_exist",
    "build_step",
    "build_step_space",
    "build_step_config",
    "run_step",
    "create_db_engine",
    "ECCToolsModule",
    "ECCToolsPlot",
    "build_step_metrics",
    "EccSubFlow",
    "EccSubFlowEnum",
    "EccChecklist",
]
