"""Bind a reusable Filler GDS to the exact layout, technology and merge result."""

from pathlib import Path

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.utility import json_read, json_write
from chipcompiler.utility.compressed_io import link_or_copy_atomic

from .gds_merge import (
    _file_sha256,
    gds_merge_metadata_path,
    harden_gds_merge_advisory,
    missing_declared_gds_paths,
    workspace_gds_sources,
)
from .geometry_reuse import accepted_design


def provenance_path(gds: Path) -> Path:
    return gds.with_name(gds.name + ".provenance.json")


def _identity(workspace: Workspace, layout: Path, merge: dict) -> dict:
    pdk = workspace.pdk
    if not pdk.mapping_file:
        raise ValueError("Missing GDS layer map")
    lefs = [*([pdk.tech] if pdk.tech else []), *pdk.lefs]
    db_path = workspace.config.get("db") if workspace.config else None
    if db_path and Path(db_path).is_file():
        db_cfg = json_read(db_path)
        db_lefs = (db_cfg.get("INPUT") or {}).get("lef_paths") if isinstance(db_cfg, dict) else None
        if isinstance(db_lefs, list) and db_lefs:
            lefs = [*([pdk.tech] if pdk.tech else []), *(Path(p) for p in db_lefs if p)]
    missing = missing_declared_gds_paths(workspace)
    if missing:
        raise ValueError(f"Declared PDK GDS libraries are missing: {', '.join(missing)}")
    base, discovered = workspace_gds_sources(workspace)
    libraries = [*base, *discovered]
    if not libraries:
        raise ValueError("Missing GDS libraries")
    return {
        "schema_version": 1,
        "top_module": workspace.design.top_module or workspace.design.name,
        "def_sha256": _file_sha256(layout),
        "mapping_sha256": _file_sha256(pdk.mapping_file),
        "lef_sha256": [_file_sha256(path) for path in lefs],
        "gds_library_sha256": [_file_sha256(path) for path in libraries],
        "discovered_macro_gds": [
            {"sha256": _file_sha256(path), "masters": sorted(masters)}
            for path, masters in discovered.items()
        ],
        "merge": merge,
    }


def record_filler_provenance(workspace: Workspace, step: EccStep) -> None:
    gds = step.output.gds
    if not gds or not step.output.def_:
        return
    sidecar = provenance_path(gds)
    sidecar.unlink(missing_ok=True)
    merge = json_read(gds_merge_metadata_path(gds))
    if merge.get("status") != "complete" or merge.get("missing_count") != 0:
        return
    try:
        identity = _identity(workspace, step.output.def_, merge)
        if not json_write(sidecar, identity):
            raise OSError(f"Cannot write {sidecar}")
    except (OSError, ValueError, RuntimeError) as exc:
        workspace.logger.warning("Filler GDS reuse unavailable: %s", exc)


def reuse_filler_gds(workspace: Workspace, step: EccStep) -> bool:
    target = step.output.gds
    if not target or not step.input.def_:
        return False
    provenance_path(target).unlink(missing_ok=True)
    output = accepted_design(workspace, step, filler_only=True)
    if output is None:
        return False
    source = output / f"{workspace.design.name}_filler.gds"
    try:
        if (
            source.is_symlink()
            or not source.is_file()
            or not source.stat().st_size
            or harden_gds_merge_advisory(source) is not None
        ):
            return False
        merge = json_read(gds_merge_metadata_path(source))
        identity = _identity(workspace, step.input.def_, merge)
        if json_read(provenance_path(source)) != identity:
            return False
        link_or_copy_atomic(source, target)
        if not json_write(provenance_path(target), identity) or not json_write(
            gds_merge_metadata_path(target), merge
        ):
            raise OSError("Cannot publish Harden GDS metadata")
        return True
    except (OSError, ValueError, RuntimeError) as exc:
        workspace.logger.warning("Cannot reuse Filler GDS: %s", exc)
        return False
