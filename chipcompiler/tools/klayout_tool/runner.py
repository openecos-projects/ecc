"""Dynamic step dispatcher for KLayout post-harden steps and GDS image rendering."""

import importlib

from chipcompiler.data import EccStep, SkippableStepEnum, Workspace, WorkspaceStep
from chipcompiler.tools.klayout_tool.module import KlayoutModule
from chipcompiler.tools.klayout_tool.utility import is_eda_exist

#: Step name -> ``(submodule_path, handler_function_name)``.
#: Wave 2 PRs land each submodule independently without editing this file.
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
    """Dispatch a KLayout post-harden step to its registered submodule handler."""
    _ = ecc_module
    target = _STEP_HANDLERS.get(step.name)
    if target is None:
        raise NotImplementedError(f"KLayout step {step.name!r} handler is not installed")
    module_name, func_name = target
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            raise NotImplementedError(
                f"KLayout step {step.name!r} handler is not installed"
            ) from None
        raise
    handler = getattr(module, func_name, None)
    if not callable(handler):
        raise NotImplementedError(f"KLayout step {step.name!r} handler is not installed")
    return bool(handler(workspace, step))


def save_gds_image(workspace: Workspace, step: WorkspaceStep) -> bool:
    """Render a layout thumbnail image from the step's GDS output."""
    if not is_eda_exist():
        return False
    klayout_module = KlayoutModule(workspace=workspace, step=step)
    return klayout_module.save_layout_image()
