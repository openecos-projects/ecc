from typing import TYPE_CHECKING, TypeGuard

from chipcompiler.data.tool.config_reads import ECC_READS as STEP_CONFIG_READS
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace

from .builder import build_step, build_step_config, build_step_space
from .checklist import EccChecklist
from .metrics import build_step_metrics
from .module import EccDbModule, EccModule, ECCToolsModule
from .runner import create_db_engine
from .runner import run_step as _run_step
from .subflow import EccSubFlow, EccSubFlowEnum
from .utility import is_eda_exist

# ECCToolsPlot pulls in matplotlib through the utility plot helpers, so it is
# re-exported lazily via PEP 562 instead of at package import time.
_PLOT_EXPORTS = frozenset({"ECCToolsPlot"})

if TYPE_CHECKING:
    from .plot import ECCToolsPlot

    class _NativeToolError(Exception):
        canonical_code: str
        substage: str
        operation: str
        rule_id: str

else:
    # Hidden from type checkers so unknown attributes still fail statically.
    def __getattr__(name: str):
        if name in _PLOT_EXPORTS:
            from . import plot

            return getattr(plot, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(set(globals()) | _PLOT_EXPORTS)


def _is_native_error(exc: Exception) -> TypeGuard["_NativeToolError"]:
    import sys

    # A binding may have failed to load. Never import it while diagnosing that failure.
    binding = sys.modules.get("ecc_tools_bin.ecc_py")
    return isinstance(exc, getattr(binding, "NativeToolError", ()))


def run_step(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    from chipcompiler.analysis.diagnostics.origin import reported_tool_error
    from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
    from chipcompiler.tools.ecc.inputs import check_native_inputs
    from chipcompiler.utility.log import flush_stdio
    from chipcompiler.utility.tool_log import LogMark, read_log_lines

    flush_stdio()
    mark = LogMark.take(step.log.file)

    def diagnose(message: str = "") -> StepDiagnosticError | None:
        flush_stdio()
        try:
            check_native_inputs(workspace, step)
        except StepDiagnosticError as error:
            return error
        lines = read_log_lines(step.log.file, mark) or []
        return reported_tool_error(step.name, lines, message=message)

    try:
        ok = _run_step(workspace, step, ecc_module)
    except StepDiagnosticError:
        flush_stdio()
        raise
    except Exception as exc:
        if error := diagnose(str(exc)):
            raise error from exc
        if _is_native_error(exc):
            raise StepDiagnosticError(
                StructuredStepError(
                    code=exc.canonical_code,
                    message=str(exc),
                    kind="input_error" if isinstance(exc, ValueError) else "tool_error",
                    substage=exc.substage,
                    facts={"operation": exc.operation, "rule_id": exc.rule_id},
                )
            ) from exc
        raise
    if ok is False and (error := diagnose()):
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
    "EccDbModule",
    "EccModule",
    "ECCToolsPlot",
    "build_step_metrics",
    "EccSubFlow",
    "EccSubFlowEnum",
    "EccChecklist",
]
