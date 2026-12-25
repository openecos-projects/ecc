"""Reference the producing step's geometry without storing another snapshot."""

from pathlib import Path

from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.storage import within
from chipcompiler.tools.geometry import AUXILIARY_FILES, CORE_FILES, INSTANCING_FILES, read_manifest

GEOMETRY_FILES = {
    *CORE_FILES,
    *AUXILIARY_FILES,
    *INSTANCING_FILES,
    "view",
    "drc",
    "clock_tree_meta",
    "clock_tree_nodes",
    "clock_tree_edges",
    "clock_tree_timing",
    "clock_tree_strings",
}


def reference_geometry(source: Path) -> dict:
    """Bind the existing snapshot by content; reruns invalidate the recording."""
    fields = read_manifest(source)
    files = {source.name: fingerprint(source)}
    for key in sorted(
        (GEOMETRY_FILES & fields.keys()) | {key for key in fields if key.startswith("display.")}
    ):
        value = fields[key]
        if not value:
            continue
        origin = within(source.parent, source.parent / value)
        relative = origin.relative_to(source.parent.resolve()).as_posix()
        files[relative] = fingerprint(origin)
    return {
        "shared_geometry": {
            "manifest": source.name,
            "files": files,
            "clock_tree": bool(fields.get("clock_tree_meta")),
        }
    }
