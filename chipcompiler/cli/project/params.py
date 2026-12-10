"""Project parameter resolution and validation."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from chipcompiler.cli.project.config import ProjectConfig, resolve_pdk_overrides, resolve_pdk_root
from chipcompiler.data.pdk import PDK, get_pdk
from chipcompiler.data.step_parameters import STEP_PARAMS_KEY, split_step_key
from chipcompiler.data.types import StepEnum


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


def project_placement_parameters(cfg: ProjectConfig, overrides: Mapping[str, object]) -> dict:
    """Resolve a project's placement parameters using the actual tool profile."""
    from chipcompiler.data.workspace.tool_configs import tool_config
    from chipcompiler.tools.ecc_dreamplace import builder

    pdk = project_parameter_pdk(cfg)
    assert pdk is not None
    base = tool_config(Path(builder.__file__).parent / "configs", builder.STEP_CONFIG_FILE, pdk)
    values = placement_overrides(overrides)
    return builder.resolve_placement_parameters(
        base, {STEP_PARAMS_KEY: {StepEnum.PLACEMENT.value: values}}, pdk.name
    )


def placement_overrides(overrides: Mapping[str, object]) -> dict[str, object]:
    return {
        param: value
        for key, value in overrides.items()
        for step, param in (split_step_key(key),)
        if step == StepEnum.PLACEMENT.value
    }


def validate_pdk_target(schema, value, cfg) -> str | None:
    if schema.pdk_target is None:
        return None
    from chipcompiler.cli.project.config import _validate_pdk_contents

    overrides = dict(cfg.pdk_overrides)
    overrides[schema.pdk_target] = value
    candidate = replace(cfg, pdk_overrides=overrides)
    return _validate_pdk_contents(
        candidate.pdk_name,
        resolve_pdk_root(candidate),
        resolve_pdk_overrides(candidate),
    )
