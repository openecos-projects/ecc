"""Direct worker entry points for the PlaceOpt tool module and ECC macro placer."""

import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.data.tool.model import ToolManifest
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import StepDiagnosticError, StructuredStepError
from chipcompiler.runtime.protocol.termination import FATAL_NATIVE_SIGNAL_CODES
from chipcompiler.runtime.spi.tool import StepReport

from .adapter import PlaceOptToolAdapter, execute_workspace_step

if TYPE_CHECKING:
    from chipcompiler.tools.ecc.module import ECCToolsModule


def _diagnostic(code: str, message: str) -> StepDiagnosticError:
    return StepDiagnosticError(StructuredStepError(code=code, message=message, kind="tool_error"))


def _check_exit(report: StepReport) -> None:
    if report.status == "crashed":
        last = report.invocations[-1]
        signum = last.signal_number or -(last.raw_returncode or 0)
        raise _diagnostic(
            FATAL_NATIVE_SIGNAL_CODES.get(signum, "tool.native_crash"),
            f"PlaceOpt crashed with signal {signum}",
        )
    if report.status == "timed_out":
        raise _diagnostic("resource.step_timeout", "PlaceOpt invocation timed out")
    if report.status == "violated":
        raise _diagnostic("tool.protocol_violation", "Invalid or unsuccessful PlaceOpt result")


def run_step(
    workspace: Workspace, step: EccStep, ecc_module: "ECCToolsModule | None" = None
) -> bool:
    with Path(__file__).with_name("tool.toml").open("rb") as stream:
        manifest = ToolManifest.from_dict(tomllib.load(stream))
    report = execute_workspace_step(PlaceOptToolAdapter(manifest), workspace, step, ecc_module)
    _check_exit(report)
    return report.status == "ok"


def run_macro_placement(
    workspace: Workspace, step: EccStep, ecc_module: "ECCToolsModule | None" = None
) -> bool:
    if step.name != StepEnum.MACRO_PLACEMENT:
        raise ValueError("PlaceOpt macro placement requires a macro placement step")
    return run_step(workspace, step, ecc_module)
