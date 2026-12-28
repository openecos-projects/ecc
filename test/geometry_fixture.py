"""Native instancing fields shared by geometry consumer tests."""

from pathlib import Path

V2_FILES = {
    "masters_geom": "geometry.masters_geom.bin",
    "masters_rects": "geometry.masters_rects.bin",
    "vias_geom": "geometry.vias_geom.bin",
    "vias_rects": "geometry.vias_rects.bin",
    "instances": "geometry.instances.bin",
    "via_instances": "geometry.vias.bin",
    "wires": "geometry.wires.bin",
}
V2_COUNTS = {
    "instance_count": "3",
    "via_instance_count": "0",
    "master_geom_count": "2",
    "via_geom_count": "0",
    "wire_count": "1",
}


def write_manifest(geometry: Path, version: int = 2, *, epoch: int | None = None) -> Path:
    directory = geometry / f"epochs/{epoch}" if epoch else geometry
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        key: f"geometry.{key}.bin"
        for key in ("meta", "shapes", "owners", "payload", "names", "name_index", "sidmap")
    }
    lines = [
        f"schema_version={version}",
        "shape_count=1",
        "owner_count=1",
        "payload_size=1",
        "dbu_per_micron=1000",
    ]
    if epoch:
        lines.append(f"active_epoch={epoch}")
    if version == 2:
        files.update(V2_FILES, grids="geometry.grids.txt")
        lines.extend(f"{key}={value}" for key, value in V2_COUNTS.items())
    else:
        files["view"] = "geometry.view.bin"
    for key, name in files.items():
        path = directory / name
        path.write_bytes(b"x")
        lines.append(f"{key}={path.relative_to(geometry)}")
    manifest = geometry / "geometry.manifest"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest
