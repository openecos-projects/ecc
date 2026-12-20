"""Compatibility alias for ``chipcompiler.storage.ledger.recovery``."""

import sys

from chipcompiler.storage.ledger import recovery as _canonical
from chipcompiler.storage.ledger.recovery import (
    json_write,
    recover_interrupted_run,
)

__all__ = ["json_write", "recover_interrupted_run"]

sys.modules[__name__] = _canonical
