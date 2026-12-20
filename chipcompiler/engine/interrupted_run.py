"""Preserve the original module identity for callers supplying recovery I/O."""

import sys

from chipcompiler.storage import recovery
from chipcompiler.storage.recovery import recover_interrupted_run as recover_interrupted_run

sys.modules[__name__] = recovery
