"""Recording eligibility shared by the worker and parent."""

from chipcompiler.data.flow.definition import StepEnum, rtl2gds_step_names

SUPPORTED = frozenset(rtl2gds_step_names()) | {StepEnum.LEC}


def read_settings(workspace) -> bool:
    """Read the canonical ECC CLI parameter; missing means disabled."""
    data = workspace.parameters.data.get("replay", {})
    if not isinstance(data, dict) or type(data.get("enabled", False)) is not bool:
        raise ValueError("replay.enabled must be a boolean")
    return data.get("enabled", False)
