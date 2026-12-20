"""Compatibility exports for the original Python API."""

from chipcompiler.diagnostics.core.catalog import _CATALOG, Guidance, enrich_error_record

__all__ = [
    "Guidance",
    "_CATALOG",
    "enrich_error_record",
]
