"""Resolve ECC design inputs separately from worker-owned native initialization."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility.path import PathArg, require_path

from .artifact_reuse import existing_input_bundle, existing_input_path
from .module import EccDbModule


class EccDesignReadError(RuntimeError):
    """Raised when ECC cannot construct a database from a design input."""


@dataclass(frozen=True)
class DesignInputSpec:
    db_config: PathArg
    tech_lef: PathArg = ""
    lefs: tuple[PathArg, ...] = ()
    def_path: str | None = None
    verilog_path: str | None = None
    top_module: str = ""
    bundle_path: Path | None = None
    netlist_only: bool = False


def resolve_design_input(
    workspace: Workspace, step: WorkspaceStep, *, netlist_only: bool = False
) -> DesignInputSpec | None:
    if step.name == StepEnum.SYNTHESIS.value:
        return None
    db_config = workspace.config.get("db") or ""
    if bundle := existing_input_bundle(step):
        return DesignInputSpec(db_config, bundle_path=bundle, netlist_only=netlist_only)
    def_path = existing_input_path(step.input.def_)
    verilog_path = existing_input_path(step.input.verilog)
    if def_path is None and verilog_path is None:
        return None
    return DesignInputSpec(
        db_config=db_config,
        tech_lef=workspace.pdk.tech or "",
        lefs=tuple(workspace.pdk.lefs),
        def_path=def_path,
        verilog_path=verilog_path,
        top_module=workspace.design.top_module,
    )


def require_design_input(
    workspace: Workspace, step: WorkspaceStep, *, netlist_only: bool = False
) -> DesignInputSpec:
    spec = resolve_design_input(workspace, step, netlist_only=netlist_only)
    if spec is None:
        raise EccDesignReadError(
            f"{step.name} requires a Binary v3 bundle, DEF or Verilog design input"
        )
    return spec


@contextmanager
def corner_design_input(
    workspace: Workspace,
    step: WorkspaceStep,
    module: EccDbModule,
    *,
    netlist_only: bool = False,
    live: bool = False,
) -> Iterator[DesignInputSpec]:
    """Do not dispatch an old bundle when the caller has edited the loaded database."""
    bundle = existing_input_bundle(step)
    if bundle is not None and module.loaded_from_bundle(bundle):
        yield DesignInputSpec(
            workspace.config.get("db") or "", bundle_path=bundle, netlist_only=netlist_only
        )
        return
    if bundle is None and not live:
        yield require_design_input(workspace, step, netlist_only=netlist_only)
        return
    data_dir = require_path(step.data.dir, "Corner data directory")
    data_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f"ecc-{step.name}-", dir=data_dir) as directory:
        snapshot = Path(directory) / "design.edb"
        if module.save_data(snapshot, codec="none") is False or not snapshot.is_file():
            raise EccDesignReadError(f"Cannot save Binary v3 bundle: {snapshot}")
        yield DesignInputSpec(
            workspace.config.get("db") or "", bundle_path=snapshot, netlist_only=netlist_only
        )


def load_design_into_module(
    module: EccDbModule,
    spec: DesignInputSpec,
    *,
    work_dir: PathArg,
    feature_dir: PathArg,
    require_def: bool = False,
) -> bool:
    """Load the bundle first. LVS reads its Verilog separately from the database."""
    module.init_config(db_config=spec.db_config, output_dir=work_dir, feature_dir=feature_dir)
    if spec.bundle_path is not None:
        kind, path = "EccDB Binary v3", spec.bundle_path
        read = partial(
            module.open_binary_netlist
            if spec.netlist_only and isinstance(module, EccDbModule)
            else module.load_data,
            path,
        )
    else:
        module.init_techlef(spec.tech_lef)
        module.init_lefs(list(spec.lefs))
        if spec.def_path is not None:
            kind, path = "DEF", spec.def_path
            read = partial(module.read_def, path)
        elif not require_def and spec.verilog_path is not None:
            kind, path = "Verilog", spec.verilog_path
            read = partial(module.read_verilog, verilog=path, top_module=spec.top_module)
        else:
            return False

    message = f"ECC failed to read {kind} input: {path}"
    try:
        loaded = read()
    except Exception as error:
        raise EccDesignReadError(message) from error
    if not loaded:
        raise EccDesignReadError(message)
    return True
