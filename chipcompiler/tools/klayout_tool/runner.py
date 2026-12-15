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


def _load_step_handler(step_name: str):
    target = _STEP_HANDLERS.get(step_name)
    if target is None:
        return None
    module_name, func_name = target
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            return None
        raise
    handler = getattr(module, func_name, None)
    return handler if callable(handler) else None


def is_klayout_step_installed(step_name: str) -> bool:
    """Return True iff the Wave 2 handler submodule for *step_name* is installed."""
    return _load_step_handler(step_name) is not None


def run_step(workspace: Workspace, step: EccStep, ecc_module: object | None = None) -> bool:
    """Dispatch a KLayout post-harden step to its registered submodule handler."""
    _ = ecc_module
    handler = _load_step_handler(step.name)
    if handler is None:
        raise NotImplementedError(f"KLayout step {step.name!r} handler is not installed")
    return bool(handler(workspace, step))


def save_gds_image(workspace: Workspace, step: WorkspaceStep) -> bool:
    """Render a layout thumbnail image from the step's GDS output."""
    if not is_eda_exist():
        return False
    klayout_module = KlayoutModule(workspace=workspace, step=step)
    return klayout_module.save_layout_image()
