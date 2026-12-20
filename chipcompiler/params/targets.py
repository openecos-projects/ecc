"""Compatibility alias for ``chipcompiler.data.parameter_targets``."""

import sys

from chipcompiler.data import parameter_targets as _canonical
from chipcompiler.data.parameter_targets import MISSING as MISSING
from chipcompiler.data.parameter_targets import derive_parameter_configs as derive_parameter_configs
from chipcompiler.data.parameter_targets import stored_value as stored_value

sys.modules[__name__] = _canonical
