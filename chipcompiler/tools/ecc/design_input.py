"""Resolve ECC design inputs separately from worker-owned native initialization."""

import os
from dataclasses import dataclass

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility.path import PathArg

from .module import ECCToolsModule


class EccDesignReadError(RuntimeError):
    """Raised when ECC cannot construct a database from a design input."""


@dataclass(frozen=True)
class DesignInputSpec:
    db_config: PathArg
    tech_lef: PathArg
    lefs: tuple[PathArg, ...]
    def_path: str | None
    verilog_path: str | None
    top_module: str


def existing_input_path(path: PathArg | None) -> str | None:
    """Prefer the compressed input regardless of which spelling was configured."""
    if not path:
        return None
    plain = os.fspath(path).removesuffix(".gz")
    for candidate in (f"{plain}.gz", plain):
        if os.path.exists(candidate):
            return candidate
    return None


def resolve_design_input(workspace: Workspace, step: WorkspaceStep) -> DesignInputSpec | None:
    if step.name == StepEnum.SYNTHESIS.value:
        return None
    def_path = existing_input_path(step.input.def_)
    verilog_path = existing_input_path(step.input.verilog)
    if def_path is None and verilog_path is None:
        return None
    return DesignInputSpec(
        db_config=workspace.config.get("db") or "",
        tech_lef=workspace.pdk.tech or "",
        lefs=tuple(workspace.pdk.lefs),
        def_path=def_path,
        verilog_path=verilog_path,
        top_module=workspace.design.top_module,
    )


def require_design_input(workspace: Workspace, step: WorkspaceStep) -> DesignInputSpec:
    spec = resolve_design_input(workspace, step)
    if spec is None:
        raise EccDesignReadError(f"{step.name} requires a DEF or Verilog design input")
    return spec


def load_design_into_module(
    module: ECCToolsModule,
    spec: DesignInputSpec,
    *,
    work_dir: PathArg,
    feature_dir: PathArg,
    require_def: bool = False,
) -> bool:
    """Load DEF preferentially; LVS reads its Verilog separately from the database."""
    module.init_config(db_config=spec.db_config, output_dir=work_dir, feature_dir=feature_dir)
    module.init_techlef(spec.tech_lef)
    module.init_lefs(list(spec.lefs))

    if spec.def_path is not None:
        kind, path = "DEF", spec.def_path
    elif not require_def and spec.verilog_path is not None:
        kind, path = "Verilog", spec.verilog_path
    else:
        return False

    message = f"ECC failed to read {kind} input: {path}"
    try:
        loaded = (
            module.read_def(path)
            if spec.def_path is not None
            else module.read_verilog(verilog=path, top_module=spec.top_module)
        )
    except Exception as error:
        raise EccDesignReadError(message) from error
    if not loaded:
        raise EccDesignReadError(message)
    return True
