"""Compatibility alias for ``chipcompiler.storage.artifacts.request``."""

import sys

from chipcompiler.storage.artifacts import request as _canonical
from chipcompiler.storage.artifacts.request import (
    _link,
    build_step_request,
    step_inputs,
    upstream_responses,
)

__all__ = ["_link", "build_step_request", "step_inputs", "upstream_responses"]

sys.modules[__name__] = _canonical
