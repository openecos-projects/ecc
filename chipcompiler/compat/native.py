"""Default native checks for the original diagnostic Python entry points."""

from chipcompiler.data import EccStep, Workspace
from chipcompiler.tools.yosys import hierarchy

__all__ = ["check_native_inputs", "hierarchy"]


def check_native_inputs(workspace: Workspace, step: EccStep) -> None:
    from chipcompiler.tools.ecc.inputs import check_native_inputs as check

    check(workspace, step)
