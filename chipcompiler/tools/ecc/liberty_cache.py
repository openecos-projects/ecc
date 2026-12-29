"""Track the one Liberty set currently loaded by each process-global ECC binding."""

import os
from collections.abc import Sequence
from typing import Protocol

from chipcompiler.utility.path import PathArg


class _LibertyLoader(Protocol):
    def lib_init(self, *, lib_paths: Sequence[PathArg]) -> bool: ...


_FileSignature = tuple[str, int, int, int, int, int]
_loaded: dict[int, tuple[_FileSignature, ...]] = {}


def liberty_signature(lib_paths: Sequence[PathArg]) -> tuple[_FileSignature, ...] | None:
    """Preserve native load order and detect both in-place edits and replacements."""
    if not lib_paths:
        return None
    files = []
    try:
        for raw in lib_paths:
            st = os.stat(raw)
            files.append(
                (
                    os.path.abspath(raw),
                    st.st_dev,
                    st.st_ino,
                    st.st_mtime_ns,
                    st.st_ctime_ns,
                    st.st_size,
                )
            )
    except OSError:
        return None
    return tuple(files)


def invalidate_liberty_cache(native_ecc: object) -> None:
    _loaded.pop(id(native_ecc), None)


def ensure_liberty_loaded(native_ecc: _LibertyLoader, lib_paths: Sequence[PathArg]) -> bool:
    signature = liberty_signature(lib_paths)
    if signature is not None and _loaded.get(id(native_ecc)) == signature:
        return True

    # Even a failed load may have replaced part of the previous native state.
    invalidate_liberty_cache(native_ecc)
    if not native_ecc.lib_init(lib_paths=lib_paths):
        return False
    if signature is not None:
        _loaded[id(native_ecc)] = signature
    return True
