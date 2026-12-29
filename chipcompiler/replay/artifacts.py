"""Reference the producing step's geometry without storing another snapshot."""

from pathlib import Path

from chipcompiler.data.artifacts.geometry import manifest_version, read_manifest, side_files
from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.storage import within


def reference_geometry(source: Path) -> dict:
    """Bind the existing snapshot by content; reruns invalidate the recording."""
    fields = read_manifest(source)
    manifest_version(fields)
    files = {source.name: fingerprint(source)}
    for key in sorted(side_files(fields)):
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
