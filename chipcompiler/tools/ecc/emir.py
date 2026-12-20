"""Public ECC step entry point with the standard worker operations."""

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace

from .emir_artifacts import SYNTHETIC_TECHNOLOGY_NAME as SYNTHETIC_TECHNOLOGY_NAME
from .emir_artifacts import technology_is_synthetic as technology_is_synthetic
from .execution import emir
from .execution.emir import _resolve_ploc_for_step as _resolve_ploc_for_step
from .execution.emir import _typical_spef_path as _typical_spef_path
from .execution.emir import _upstream_directories as _upstream_directories
from .module import ECCToolsModule
from .runner import _operations


def run_emir(workspace: Workspace, step: EccStep, ecc_module: ECCToolsModule | None = None) -> bool:
    return emir.run_emir(workspace, step, ecc_module, ops=_operations())
