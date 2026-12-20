"""Project parameter resolution and validation."""

from collections.abc import Mapping

from chipcompiler.data.pdk import PDK, get_pdk
from chipcompiler.data.step_parameters import split_step_key
from chipcompiler.data.types import StepEnum
from chipcompiler.project.config import ProjectConfig, resolve_pdk_overrides, resolve_pdk_root


def project_parameter_pdk(cfg: ProjectConfig | None) -> PDK | None:
    """Resolve parameter defaults against the same PDK root as the project's workspace."""
    if cfg is None:
        return None
    return get_pdk(
        cfg.pdk_name,
        resolve_pdk_root(cfg),
        overrides=resolve_pdk_overrides(cfg),
        validate=False,
    )


def placement_overrides(overrides: Mapping[str, object]) -> dict[str, object]:
    return {
        param: value
        for key, value in overrides.items()
        for step, param in (split_step_key(key),)
        if step == StepEnum.PLACEMENT.value
    }
