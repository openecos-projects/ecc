"""Compatibility alias for ``chipcompiler.storage.artifacts.publication``."""

import sys

from chipcompiler.storage.artifacts import publication as _canonical
from chipcompiler.storage.artifacts.publication import (
    publish_step_artifacts,
)

__all__ = ["publish_step_artifacts"]

sys.modules[__name__] = _canonical
