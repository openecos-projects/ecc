"""Build KLayout post-harden flow steps by reusing the canonical ECC step layout."""

from pathlib import Path

from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc import builder as ecc_builder


def build_step(
    workspace: Workspace,
    step_name: str,
    input_def: Path | None,
    input_verilog: Path | None,
    input_db: Path | str | None = None,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    output_gds: Path | None = None,
    *,
    step_directory: Path | None = None,
    input_gds: Path | None = None,
) -> EccStep:
    """Build a KLayout post-harden step with standard ECC directory/artifact paths."""
    return ecc_builder.build_step(
        workspace=workspace,
        step_name=step_name,
        input_def=input_def,
        input_verilog=input_verilog,
        input_db=input_db,
        output_def=output_def,
        output_verilog=output_verilog,
        output_gds=output_gds,
        step_directory=step_directory,
        tool=ToolName.KLAYOUT.value,
        input_gds=input_gds,
    )


def build_step_space(step: EccStep) -> None:
    """Create the workspace directories for a KLayout post-harden step."""
    if step.directory is None:
        raise ValueError(f"{step.name} step directory is not configured")
    step_directory = Path(step.directory)
    for directory in (
        step_directory,
        Path(step.output.dir or step_directory / "output"),
        Path(step.data.dir or step_directory / "data"),
        Path(step.feature.dir or step_directory / "feature"),
        Path(step.report.dir or step_directory / "report"),
        Path(step.log.dir or step_directory / "log"),
        Path(step.script.dir or step_directory / "script"),
        Path(step.analysis.dir or step_directory / "analysis"),
    ):
        directory.mkdir(parents=True, exist_ok=True)


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    """Prepare step configuration (no-op for KLayout; scripts come from the PDK)."""
    _ = (workspace, step)
