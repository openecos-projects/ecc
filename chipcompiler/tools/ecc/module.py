"""Public names for the worker's ECC database module."""

import os

from .eccdb_module import EccDbModule, EccModule
from .native_steps import STA_OUTPUT_MODES as STA_OUTPUT_MODES
from .native_steps import _normalize_sta_output_modes as _normalize_sta_output_modes

# Embedded tools must raise exceptions instead of terminating the worker.
os.environ.setdefault("ECC_LOGGER_THROW_ON_ERROR", "1")

ECCToolsModule = EccDbModule

__all__ = ["ECCToolsModule", "EccDbModule", "EccModule"]
