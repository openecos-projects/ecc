"""Compatibility alias for ``chipcompiler.storage.ledger.options``."""

import sys

from chipcompiler.storage.ledger import options as _canonical
from chipcompiler.storage.ledger.options import (
    declared_step_subprocess,
    save_ledger,
    save_step_subprocess,
)

__all__ = ["declared_step_subprocess", "save_ledger", "save_step_subprocess"]

sys.modules[__name__] = _canonical
