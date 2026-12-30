"""Reference the producing step's geometry without storing another snapshot."""

from pathlib import Path

from chipcompiler.data.artifacts.geometry import manifest_version, read_manifest, side_files
from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.storage import within
from chipcompiler.utility.binary_v3_toc import BUNDLE_DOMAIN, PACK_CLOCK_TREE_POD, inspect_binary_v3


def step_geometry(step) -> Path | None:
    output = getattr(step, "output", None)
    database = getattr(output, "db", None)
    if database and Path(database).suffix == ".edb":
        return Path(database)
    manifest = getattr(output, "geometry_manifest", None)
    return Path(manifest) if manifest else None


def display_manifest(step) -> Path | None:
    geometry = step_geometry(step)
    if geometry and geometry.suffix == ".edb":
        return geometry.with_name("display.manifest")
    return geometry


def reference_geometry(source: Path, *, display: Path | None = None) -> dict:
    """Bind the existing snapshot by content; reruns invalidate the recording."""
    files = {source.name: fingerprint(source)}
    embedded_clock_tree = False
    if source.suffix == ".edb":
        fields = read_manifest(display) if display else {}
        if display:
            files[display.name] = fingerprint(display)
        try:
            toc = inspect_binary_v3(source)
        except (OSError, ValueError):
            # Older recordings can still be bound by digest and display sidecars.
            pass
        else:
            embedded_clock_tree = toc.domain == BUNDLE_DOMAIN and toc.has_chunk(PACK_CLOCK_TREE_POD)
    else:
        fields = read_manifest(source)
        manifest_version(fields)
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
            "clock_tree": embedded_clock_tree or bool(fields.get("clock_tree_meta")),
        }
    }
