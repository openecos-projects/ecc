"""Export step GDS with PDK layouts and post-process abstract or legacy GDS.

The native EccDB ``GdsDesignExporter`` merges the PDK structures transitively
referenced by the design and emits a single top cell. It uses reusable
``Master_<cell>`` abstracts for masters absent from the PDK libraries.
``merge_pdk_gds`` provides KLayout post-processing for abstract or legacy GDS.
"""

import logging
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.data import EccStep, Workspace
from chipcompiler.data.pdk import PDK
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule, eccdb_capability
from chipcompiler.utility.log import Logger

MASTER_PREFIX = "Master_"
_LEF_SUFFIXES = ("_ecos", "_ant")
_NO_PDK_GDS_WARNING = "No PDK GDS libraries configured (pdk.gds); %s keeps abstract cells"


@dataclass
class GdsMergeResult:
    merged: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def derive_gds_from_lefs(lefs: Iterable[Path]) -> list[Path]:
    """Guess GDS libraries from LEF paths laid out as ``<lib>/lef/<name>[_ecos][_ant].lef``."""
    found: list[Path] = []
    for lef in lefs:
        stem = Path(lef).stem
        while True:
            trimmed = stem
            for suffix in _LEF_SUFFIXES:
                trimmed = trimmed.removesuffix(suffix)
            if trimmed == stem:
                break
            stem = trimmed
        candidate = Path(lef).parent.parent / "gds" / f"{stem}.gds"
        if candidate.is_file() and candidate not in found:
            found.append(candidate)
    return found


def pdk_gds_files(pdk: PDK) -> list[Path]:
    """PDK GDS libraries: configured ``pdk.gds`` when set, else derived from ``pdk.lefs``."""
    if pdk.gds:
        return [Path(path) for path in pdk.gds if Path(path).is_file()]
    return derive_gds_from_lefs(pdk.lefs)


def _native_gds_merges_transitively(ecc_module: EccModule) -> bool:
    return not isinstance(ecc_module, EccDbModule) or eccdb_capability(
        "GDS_TRANSITIVE_LIBRARY_MERGE"
    )


def _warn_abstract_masters(logger: Logger | logging.Logger, missing: list[str]) -> None:
    if missing:
        logger.warning(
            "GDS merge: no PDK layout for %d cell(s), left abstract: %s",
            len(missing),
            ", ".join(missing[:10]) + (" ..." if len(missing) > 10 else ""),
        )


def export_step_gds(workspace: Workspace, step: EccStep, ecc_module: EccModule) -> None:
    """Export GDS through EccDB with the configured or derived PDK libraries."""
    output_path = step.output.gds or ""
    libraries = pdk_gds_files(workspace.pdk)
    if output_path and not libraries:
        workspace.logger.warning(_NO_PDK_GDS_WARNING, output_path)
    native_merge = not libraries or _native_gds_merges_transitively(ecc_module)
    abstract_masters = ecc_module.gds_save(
        output_path=output_path,
        layer_map_path=workspace.pdk.mapping_file or "",
        lib_gds_paths=libraries,
    )
    if native_merge and isinstance(abstract_masters, list):
        _warn_abstract_masters(workspace.logger, abstract_masters)
    if not native_merge and not merge_pdk_cell_layouts(workspace, step):
        raise RuntimeError(f"Failed to merge PDK GDS into {output_path}")


def merge_pdk_gds(
    gds_path: str | Path,
    library_paths: Iterable[str | Path],
    logger: Logger | logging.Logger | None = None,
    *,
    top_name: str = "",
) -> GdsMergeResult:
    """Replace every ``Master_<cell>`` in ``gds_path`` with the full layout from the libraries.

    Preserve the abstract boundary and retain only the design hierarchy when
    legacy GDS includes unused PDK library definitions.
    """
    import klayout.db as db

    log = logger or logging.getLogger(__name__)
    gds_path = Path(gds_path)
    result = GdsMergeResult()

    layout = db.Layout()
    layout.read(str(gds_path))
    masters = {
        cell.name[len(MASTER_PREFIX) :]: cell
        for cell in layout.each_cell()
        if cell.name.startswith(MASTER_PREFIX)
    }
    top = layout.cell(top_name) if top_name else None
    top_index = (
        top.cell_index()
        if top is not None and top.is_top() and len(layout.top_cells()) > 1
        else None
    )
    if not masters and top_index is None:
        return result

    pending = dict(masters)
    for library_path in library_paths:
        if not pending:
            break
        library = db.Layout()
        library.read(str(library_path))
        for name in [name for name in pending if library.has_cell(name)]:
            pending.pop(name)
            masters[name].copy_tree(library.cell(name))
            result.merged.append(name)

    result.missing = sorted(pending)
    _warn_abstract_masters(log, result.missing)

    if not result.merged and top_index is None:
        return result

    options = db.SaveLayoutOptions()
    options.set_format_from_filename(str(gds_path))
    if top_index is not None:
        options.select_cell(top_index)
    suffix = "".join(gds_path.suffixes) or ".gds"
    fd, tmp_name = tempfile.mkstemp(dir=gds_path.parent, prefix=f".{gds_path.name}.", suffix=suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        layout.write(str(tmp_path), options)
        os.replace(tmp_path, gds_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    if result.merged:
        log.info("GDS merge: filled %d cell(s) from PDK GDS in %s", len(result.merged), gds_path)
    return result


def merge_pdk_cell_layouts(workspace: Workspace, step: EccStep) -> bool:
    """Fill the abstract cells of the step's GDS with the PDK std-cell/IO/macro layouts.

    Returns False only when a GDS exists and the merge itself failed.
    """
    gds_path = Path(step.output.gds) if step.output.gds else None
    if gds_path is None or not gds_path.is_file():
        return True
    libraries = pdk_gds_files(workspace.pdk)
    if not libraries:
        workspace.logger.warning(_NO_PDK_GDS_WARNING, gds_path)
        return True
    try:
        merge_pdk_gds(
            gds_path,
            libraries,
            workspace.logger,
            top_name=workspace.design.top_module or workspace.design.name,
        )
    except Exception as exc:
        workspace.logger.error("Failed to merge PDK GDS into %s: %s", gds_path, exc)
        return False
    return True
