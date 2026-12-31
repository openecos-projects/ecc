"""PlaceOpt uses the canonical ECC physical step layout."""

from pathlib import Path

from chipcompiler.data.types import ToolName
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility.path import require_path

from .config import (
    effective_config_path as effective_config_path,
)
from .config import (
    resolve_placement_parameters as resolve_placement_parameters,
)
from .config import (
    validate_workspace_placement_parameters as validate_workspace_placement_parameters,
)
from .config import (
    write_step_config as write_step_config,
)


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
    from chipcompiler.tools.ecc import builder as ecc_builder

    return ecc_builder.build_step(
        workspace,
        step_name,
        input_def,
        input_verilog,
        input_db,
        output_def,
        output_verilog,
        output_gds,
        step_directory=step_directory,
        input_gds=input_gds,
        tool=ToolName.PLACEOPT.value,
    )


# The ECC builder constructs paths only. Deferred creation uses the same contract.
deferred_step = build_step


def step_shape(
    workspace: Workspace,
    step_name: str,
    output_def: Path | None = None,
    output_verilog: Path | None = None,
    *,
    step_directory: Path | None = None,
) -> tuple[Path, Path, Path]:
    step = build_step(
        workspace,
        step_name,
        None,
        None,
        output_def=output_def,
        output_verilog=output_verilog,
        step_directory=step_directory,
    )
    return (
        require_path(step.directory, "step directory"),
        require_path(step.output.def_, "output DEF"),
        require_path(step.output.verilog, "output Verilog"),
    )


def build_step_space(step: EccStep) -> None:
    from chipcompiler.tools.ecc import builder as ecc_builder

    ecc_builder.build_step_space(step)


def build_step_config(workspace: Workspace, step: EccStep) -> None:
    from chipcompiler.tools.ecc import builder as ecc_builder

    ecc_builder.build_step_config(workspace, step)
    write_step_config(workspace, step)
