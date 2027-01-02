"""Bind output geometry by content and freeze input geometry for independent playback."""

import shutil
from pathlib import Path

from chipcompiler.data.artifacts.geometry import manifest_version, read_manifest, side_files
from chipcompiler.replay.integrity import fingerprint
from chipcompiler.replay.storage import within


def manifest_object_count(manifest: Path) -> int | None:
    """Only flat v1 snapshots include all records in the shape count."""
    try:
        fields = read_manifest(manifest)
        shapes = fields.get("shape_count", fields.get("shapes", ""))
        if fields.get("schema_version") == "1" and shapes.isdecimal():
            return int(shapes)
    except (OSError, ValueError):
        pass
    return None


def _bundle_files(source: Path, fields: dict[str, str]) -> dict[str, Path]:
    manifest_version(fields)
    root = source.parent.resolve()
    files = {source.name: source}
    for key in sorted(side_files(fields)):
        if value := fields[key]:
            origin = within(root, root / value)
            files[origin.relative_to(root).as_posix()] = origin
    return files


def freeze_input_geometry(source_manifest: Path, destination_dir: Path) -> None:
    """Publish an attempt-local copy without linking or chmod'ing sealed source inodes."""
    files = _bundle_files(source_manifest, read_manifest(source_manifest))
    staging = destination_dir.with_name(destination_dir.name + ".tmp")
    staging.mkdir()
    try:
        staging.chmod(0o755)
        for relative, origin in files.items():
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, target)
            target.chmod(0o644)
        for folder in staging.rglob("*"):
            if folder.is_dir():
                folder.chmod(0o755)
        staging.rename(destination_dir)
    except BaseException:
        shutil.rmtree(staging)
        raise


def reference_geometry(source: Path, *, key: str = "shared_geometry") -> dict:
    """Bind the existing snapshot by content; reruns invalidate the recording."""
    fields = read_manifest(source)
    files = _bundle_files(source, fields)
    return {
        key: {
            "manifest": source.name,
            "files": {relative: fingerprint(path) for relative, path in files.items()},
            "clock_tree": bool(fields.get("clock_tree_meta")),
        }
    }
