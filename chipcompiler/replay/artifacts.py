"""Reference the producing step's geometry without storing another snapshot."""

from pathlib import Path

from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.storage import within

GEOMETRY_FILES = {
    "meta",
    "shapes",
    "owners",
    "payload",
    "names",
    "name_index",
    "sidmap",
    "delta",
    "view",
    "layers",
    "sites",
    "masters",
    "vias",
    "grids",
    "connectivity",
    "nets",
    "buses",
    "groups",
    "drc",
    "clock_tree_meta",
    "clock_tree_nodes",
    "clock_tree_edges",
    "clock_tree_timing",
    "clock_tree_strings",
}


def reference_geometry(source: Path, *, display: Path | None = None) -> dict:
    """Bind the existing snapshot by content; reruns invalidate the recording."""
    manifest = source
    embedded_clock_tree = False
    if source.suffix == ".edb":
        from chipcompiler.tools.ecc.binary_v3_toc import (
            BUNDLE_DOMAIN,
            PACK_CLOCK_TREE_POD,
            inspect_binary_v3,
        )

        manifest = display
        try:
            toc = inspect_binary_v3(source)
        except (OSError, ValueError):
            embedded_clock_tree = False
        else:
            embedded_clock_tree = toc.domain == BUNDLE_DOMAIN and toc.has_chunk(PACK_CLOCK_TREE_POD)
    text = manifest.read_text(encoding="utf-8") if manifest is not None else ""
    fields = {
        key.strip(): value.strip()
        for key, value in (line.split("=", 1) for line in text.splitlines() if "=" in line)
    }
    files = {source.name: fingerprint(source)}
    if display is not None:
        files[display.name] = fingerprint(display)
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
            "clock_tree": embedded_clock_tree or bool(fields.get("clock_tree_meta")),
        }
    }
