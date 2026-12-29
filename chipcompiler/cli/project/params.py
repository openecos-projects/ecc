"""Project parameter resolution and validation."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.config_params.capabilities import native_support
from chipcompiler.data.config_params.common import ParamSchema
from chipcompiler.data.step_parameters import STEP_PARAMS_KEY
from chipcompiler.data.types import StepEnum
from chipcompiler.project.config import ProjectConfig, resolve_pdk_overrides, resolve_pdk_root
from chipcompiler.project.config.parameters import (
    placement_overrides as placement_overrides,
)
from chipcompiler.project.config.parameters import (
    project_parameter_pdk as project_parameter_pdk,
)


def unsupported_native_parameter(schema: ParamSchema | None) -> bool:
    """Reject writes to unsupported PlaceOpt fields while allowing their removal."""
    return (
        schema is not None
        and schema.config_target is not None
        and schema.config_target.config_key == "optimization"
        and native_support(schema) == "unsupported"
    )


def project_placement_parameters(cfg: ProjectConfig, overrides: Mapping[str, object]) -> dict:
    """Resolve a project's placement parameters using the actual tool profile."""
    from chipcompiler.data.workspace.tool_configs import tool_config
    from chipcompiler.tools.ecc_placeopt import config

    pdk = project_parameter_pdk(cfg)
    assert pdk is not None
    base = tool_config(Path(config.__file__).parent / "configs", config.STEP_CONFIG_FILE, pdk)
    values = placement_overrides(overrides)
    return config.resolve_placement_parameters(
        base, {STEP_PARAMS_KEY: {StepEnum.PLACEMENT.value: values}}, pdk.name
    )


def validate_pdk_target(schema, value, cfg) -> str | None:
    if schema.pdk_target is None:
        return None
    from chipcompiler.project.config import _validate_pdk_contents

    overrides = dict(cfg.pdk_overrides)
    overrides[schema.pdk_target] = value
    candidate = replace(cfg, pdk_overrides=overrides)
    return _validate_pdk_contents(
        candidate.pdk_name,
        resolve_pdk_root(candidate),
        resolve_pdk_overrides(candidate),
    )
