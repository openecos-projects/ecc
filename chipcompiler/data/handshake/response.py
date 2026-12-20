"""Compatibility alias for ``chipcompiler.storage.artifacts.response``."""

import sys

from chipcompiler.storage.artifacts import response as _canonical
from chipcompiler.storage.artifacts.response import build_step_response

__all__ = ["build_step_response"]

sys.modules[__name__] = _canonical
