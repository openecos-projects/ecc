"""Recording eligibility shared by the worker and parent."""

import os

from chipcompiler.data.flow.controls import (
    ENV_DISABLE_REPLAY as ENV_DISABLE_REPLAY,
)
from chipcompiler.data.flow.controls import (
    replay_disabled_by_env as replay_disabled_by_env,
)
from chipcompiler.data.flow.controls import (
    replay_requested,
)
from chipcompiler.data.flow.definition import StepEnum, rtl2gds_step_names

SUPPORTED = frozenset(rtl2gds_step_names()) | {StepEnum.LEC}


def active_capture_dir() -> str | None:
    """Return the active Replay capture directory, or None when disabled."""
    if replay_disabled_by_env():
        return None
    return os.environ.get("ECC_REPLAY_CAPTURE_DIR") or None


def read_settings(workspace) -> bool:
    """Read the canonical ECC CLI parameter with environment and headless gating."""
    return replay_requested(workspace)
