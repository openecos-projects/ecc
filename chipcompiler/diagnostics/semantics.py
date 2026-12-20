"""Legacy module identity for the hierarchy checker and its Yosys runtime."""

import sys

from chipcompiler.compat.native import hierarchy

sys.modules[__name__] = hierarchy
