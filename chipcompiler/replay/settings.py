"""Recording eligibility shared by the worker and parent."""

from chipcompiler.data.flow.controls import replay_requested
from chipcompiler.data.flow.definition import StepEnum, rtl2gds_step_names

SUPPORTED = frozenset(rtl2gds_step_names()) | {StepEnum.LEC}


def read_settings(workspace) -> bool:
    return replay_requested(workspace)
