"""Compatibility alias for ``chipcompiler.project.records.mpc.legacy_spec``."""

import sys

from chipcompiler.project.records.mpc import legacy_spec as _canonical
from chipcompiler.project.records.mpc.legacy_spec import _MAX_MPC_SPEC_BYTES, LegacySpecV0Adapter

__all__ = ["LegacySpecV0Adapter", "_MAX_MPC_SPEC_BYTES"]

sys.modules[__name__] = _canonical
