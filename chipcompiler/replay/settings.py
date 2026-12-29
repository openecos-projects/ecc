"""Recording eligibility shared by the worker and parent."""

from chipcompiler.data.flow.definition import StepEnum, rtl2gds_step_names

SUPPORTED = frozenset(rtl2gds_step_names()) | {StepEnum.LEC}


def read_settings(workspace) -> bool:
    """Read the canonical ECC CLI parameter. Missing means enabled."""
    data = workspace.parameters.data.get("replay", {})
    enabled = data.get("enabled", True) if isinstance(data, dict) else None
    if type(enabled) is not bool:
        raise ValueError("replay.enabled must be a boolean")
    return enabled
