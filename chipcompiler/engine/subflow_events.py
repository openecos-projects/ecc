"""Compatibility alias for ``chipcompiler.runtime.worker.events``."""

import sys

from chipcompiler.runtime.worker import events as _canonical
from chipcompiler.runtime.worker.events import (
    finalize_interrupted_subflow,
    publish_subflow_stage,
)

__all__ = ["finalize_interrupted_subflow", "publish_subflow_stage"]

sys.modules[__name__] = _canonical
