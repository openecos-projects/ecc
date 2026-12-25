"""Compatibility with ECC bindings predating versioned geometry snapshots."""

import inspect
from collections.abc import Callable
from typing import Any


def schema_kwargs(function: Callable, key: str, version: int | None) -> dict[str, Any]:
    """Check before calling: retrying a mutating edit after TypeError is unsafe."""
    if version is None:
        return {}
    if version not in (1, 2):
        raise ValueError(f"Unsupported {key}: {version}")
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        # pybind11 publishes the typed signature in the docstring, not __signature__.
        supported = f"{key}:" in (function.__doc__ or "")
    else:
        supported = key in parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()
        )
    if not supported and version == 2:
        raise ValueError(f"Installed ecc_py does not support {key}=2")
    return {key: version} if supported else {}
