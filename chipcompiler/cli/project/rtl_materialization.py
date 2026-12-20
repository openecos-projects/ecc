"""Compatibility exports for the original Python API."""

from chipcompiler.project.inputs.filelist import (
    _contained_in_tree_rel,
    _register_dest,
    materialize_rtl_filelist,
    render_rtl_filelist,
)

__all__ = [
    "_contained_in_tree_rel",
    "_register_dest",
    "materialize_rtl_filelist",
    "render_rtl_filelist",
]
