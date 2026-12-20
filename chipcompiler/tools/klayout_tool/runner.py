"""Dynamic step dispatcher for KLayout post-harden steps and GDS image rendering."""

import importlib

from chipcompiler.data.types import SkippableStepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.klayout_tool.module import KlayoutModule
from chipcompiler.tools.klayout_tool.utility import is_eda_exist

#: Step name -> ``(handler module, handler function)``. Each handler module
#: lands with its own step; until then the step fails with that reason.
_STEP_HANDLERS: dict[str, tuple[str, str]] = {
    SkippableStepEnum.CHIP_FINISH.value: (
        "chipcompiler.tools.klayout_tool.chip_finish",
        "run_chip_finish",
    ),
    SkippableStepEnum.DUMMY_FILL.value: (
        "chipcompiler.tools.klayout_tool.density",
        "run_dummy_fill",
    ),
    SkippableStepEnum.GDS_DRC.value: (
        "chipcompiler.tools.klayout_tool.drc",
        "run_gds_drc",
    ),
    SkippableStepEnum.DENSITY_CHECK.value: (
        "chipcompiler.tools.klayout_tool.density",
        "run_density_check",
    ),
    SkippableStepEnum.GDS_ANTENNA.value: (
        "chipcompiler.tools.klayout_tool.drc",
        "run_gds_antenna",
    ),
    SkippableStepEnum.GDS_LVS.value: (
        "chipcompiler.tools.klayout_tool.lvs",
        "run_gds_lvs",
    ),
}


def run_step(workspace: Workspace, step: EccStep, ecc_module: object | None = None) -> bool:
    """Run a KLayout post-harden step through its handler module.

    A step without a handler module raises, so the worker records the step as
    failed with that reason; an enabled signoff step never passes silently.
    """
    _ = ecc_module
    if step.name not in _STEP_HANDLERS:
        raise ValueError(f"{step.name!r} is not a KLayout flow step")
    module_name, func_name = _STEP_HANDLERS[step.name]
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
        raise RuntimeError(f"KLayout step {step.name!r} has no handler: {module_name}") from None
    return bool(getattr(module, func_name)(workspace, step))


def save_gds_image(workspace: Workspace, step: WorkspaceStep) -> bool:
    """Render a layout thumbnail image from the step's GDS output."""
    if not is_eda_exist():
        return False
    klayout_module = KlayoutModule(workspace=workspace, step=step)
    return klayout_module.save_layout_image()
