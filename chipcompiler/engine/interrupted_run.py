"""Preserve the original module identity for callers supplying recovery I/O."""

import sys

from chipcompiler.storage.ledger import recovery
from chipcompiler.storage.ledger.recovery import json_write as json_write
from chipcompiler.storage.ledger.recovery import recover_interrupted_run as recover_interrupted_run

sys.modules[__name__] = recovery
