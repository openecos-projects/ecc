"""Export step GDS with PDK layouts and post-process abstract or legacy GDS.

The native EccDB ``GdsDesignExporter`` merges the PDK structures transitively
referenced by the design and emits a single top cell. It uses reusable
``Master_<cell>`` abstracts for masters absent from the PDK libraries.
``merge_pdk_gds`` provides KLayout post-processing for abstract or legacy GDS.
"""

import gzip
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from chipcompiler.data.artifacts.gds import (
    _ABSTRACT_GDS_ADVISORY,
    gds_merge_metadata_path,
    harden_gds_merge_advisory,
    missing_master_summary,
)
from chipcompiler.data.artifacts.identity import file_fingerprint as _file_sha256
from chipcompiler.data.checklist import ChecklistItem, CheckOwner, CheckPolicy, CheckState
from chipcompiler.data.pdk import PDK
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule, eccdb_capability
from chipcompiler.utility import json_write
from chipcompiler.utility.log import Logger

_NO_PDK_GDS_WARNING = "No PDK GDS libraries configured (pdk.gds); %s keeps abstract cells"
MASTER_PREFIX = "Master_"
HARDEN_GDS_ARTIFACT_ITEM_ID = "artifact.harden.gds"
HARDEN_GDS_MERGE_ITEM_ID = "quality.harden.gds_merge"
_LEF_SUFFIXES = ("_ecos", "_ant")
GdsMergeStatus = Literal["complete", "partial", "abstract"]
# On a matched Master_<cell>, every abstract shape but the boundary marker is
# cleared before the PDK layout is copied in, so LEF pin/obstruction rectangles
# on mask layers do not short real geometry in post-harden DRC, density,
# antenna and LVS. (351, 12) is ICS55's CHIPBLK layer; on a PDK whose boundary
# marker sits elsewhere the marker is cleared too, which loses no mask geometry.
_PRESERVED_MASTER_LAYERS: frozenset[tuple[int, int]] = frozenset({(351, 12)})


@dataclass
class GdsMergeResult:
    merged: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    instance_counts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class GdsMergeOutcome:
    status: GdsMergeStatus
    merged_count: int
    missing_count: int
    gds_sha256: str
    advisory: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "status": self.status,
            "merged_count": self.merged_count,
            "missing_count": self.missing_count,
            "gds_sha256": self.gds_sha256,
            "advisory": self.advisory,
        }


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


def pdk_gds_files(pdk: PDK, *, include_bondpad: bool = False) -> list[Path]:
    """PDK GDS libraries: configured ``pdk.gds`` when set, else derived from ``pdk.lefs``."""
    libraries = (
        [Path(path) for path in pdk.gds if Path(path).is_file()]
        if pdk.gds
        else derive_gds_from_lefs(pdk.lefs)
    )
    if include_bondpad and pdk.bondpad_gds is not None:
        bp_gds = Path(pdk.bondpad_gds)
        if bp_gds.is_file():
            seen = {path.resolve() for path in libraries}
            if bp_gds.resolve() not in seen:
                libraries.append(bp_gds)
    return libraries


def missing_declared_gds_paths(workspace: Workspace) -> list[str]:
    """Return declared PDK/bondpad GDS library paths that are missing on disk."""
    from chipcompiler.data.workspace.floorplan_pdn import (
        read_native_bondpad_settings,
        workspace_floorplan_config_path,
    )

    missing = [str(path) for path in workspace.pdk.gds if not Path(path).is_file()]
    native_enabled, _ = read_native_bondpad_settings(
        workspace_floorplan_config_path(workspace), strict=False
    )
    if (
        native_enabled
        and workspace.pdk.bondpad_gds is not None
        and not Path(workspace.pdk.bondpad_gds).is_file()
    ):
        missing.append(str(workspace.pdk.bondpad_gds))
    return missing


def workspace_gds_sources(workspace: Workspace) -> tuple[list[Path], dict[Path, set[str]]]:
    """Return base PDK GDS libraries plus discovered sibling macro GDS layouts."""
    from chipcompiler.data.workspace.floorplan_pdn import (
        read_native_bondpad_settings,
        workspace_floorplan_config_path,
    )

    native_enabled, _ = read_native_bondpad_settings(
        workspace_floorplan_config_path(workspace), strict=False
    )
    base = pdk_gds_files(workspace.pdk, include_bondpad=native_enabled)
    discovered, _ = _resolve_macro_layouts(workspace.pdk.lefs, base)
    return base, discovered


def workspace_gds_libraries(workspace: Workspace) -> list[Path]:
    """Effective GDS libraries for *workspace*, including bondpad and sibling macro GDS."""
    base, discovered = workspace_gds_sources(workspace)
    return [*base, *discovered]


def _sibling_macro_gds(lef: Path) -> Path:
    stem = lef.with_suffix("") if lef.suffix.lower() == ".gz" else lef
    return stem.with_suffix(".gds")


def _has_unresolved_ghost_descendant(layout, cell) -> bool:
    return any(layout.cell(idx).is_ghost_cell() for idx in cell.called_cells())


def _block_masters(path: Path) -> set[str]:
    """Collect LEF BLOCK declarations without treating standard cells or pads as macros."""
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
        text = re.sub(r"#[^\n]*", "", stream.read())
    # CLASS is a macro attribute. Only the first CLASS in each MACRO belongs
    # to that master, not a CLASS in a later macro.
    masters = set()
    for block in re.split(r"(?im)^\s*MACRO\s+", text)[1:]:
        name = re.match(r"(\S+)", block)
        kind = re.search(r"(?i)\bCLASS\s+(\w+)", block)
        if name and kind and kind[1].upper() == "BLOCK":
            masters.add(name[1])
    return masters


def _resolve_macro_layouts(
    lefs: Iterable[Path],
    libraries: list[Path],
    *,
    check_all: bool = False,
) -> tuple[dict[Path, set[str]], list[str]]:
    """Resolve uncovered LEF BLOCK masters from sibling GDS files."""
    candidates: dict[Path, set[str]] = {}
    missing: set[str] = set()
    configured = {path.resolve() for path in libraries}

    for lef in lefs:
        lef_path = Path(lef)
        sibling = _sibling_macro_gds(lef_path)
        resolved_sibling = sibling.resolve()
        candidate = (
            sibling.is_file()
            and resolved_sibling != lef_path.resolve()
            and resolved_sibling not in configured
        )
        if not check_all and (not candidate or not lef_path.is_file()):
            continue
        names = _block_masters(lef_path)
        missing.update(names)
        if names and candidate:
            candidates.setdefault(resolved_sibling, set()).update(names)

    if not missing:
        return {}, []

    import klayout.db as db

    options = db.LoadLayoutOptions()
    options.create_other_layers = False
    for path in libraries:
        layout = db.Layout()
        layout.read(str(path), options)
        missing.difference_update(
            cell.name for cell in layout.each_cell() if not cell.is_ghost_cell()
        )
        if not missing:
            return {}, []

    discovered: dict[Path, set[str]] = {}
    for path, declared in candidates.items():
        wanted = declared & missing
        if not wanted:
            continue
        if gds_merge_metadata_path(path).exists() and harden_gds_merge_advisory(path):
            continue
        layout = db.Layout()
        layout.read(str(path), options)
        matched = {
            cell.name
            for cell in layout.top_cells()
            if cell.name in wanted
            and not cell.is_ghost_cell()
            and not _has_unresolved_ghost_descendant(layout, cell)
        }
        if matched:
            discovered[path] = matched
            missing -= matched

    return discovered, sorted(missing)


def missing_macro_layouts(lefs: Iterable[Path], libraries: Iterable[Path]) -> list[str]:
    """Check names available to stream-out, without loading layout geometry."""
    _, missing = _resolve_macro_layouts(lefs, list(libraries), check_all=True)
    return missing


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


def _require_declared_libraries(workspace: Workspace) -> None:
    from chipcompiler.analysis.diagnostics.origin import tool_error

    missing = missing_declared_gds_paths(workspace)
    if missing:
        raise tool_error(
            "harden.export_failed",
            "gds_merge",
            "harden",
            "Declared PDK GDS libraries are missing",
            {"paths": missing, "reason": "missing_pdk_gds"},
        )


class GdsSaveError(RuntimeError):
    """The native exporter returned an explicit failure."""


def export_step_gds(workspace: Workspace, step: EccStep, ecc_module: EccModule) -> None:
    """Export GDS through EccDB with the configured or derived PDK libraries."""
    harden = step.name == StepEnum.HARDEN.value
    if harden:
        _require_declared_libraries(workspace)
    output_path = step.output.gds or ""
    libraries = workspace_gds_libraries(workspace)
    if output_path and not libraries:
        workspace.logger.warning(_NO_PDK_GDS_WARNING, output_path)
    native_merge = not libraries or _native_gds_merges_transitively(ecc_module)
    abstract_masters = ecc_module.gds_save(
        output_path=output_path,
        layer_map_path=workspace.pdk.mapping_file or "",
        lib_gds_paths=libraries,
    )
    if abstract_masters is False:
        raise GdsSaveError(
            f"Harden failed to export GDS to {output_path}"
            if harden
            else f"Failed to save GDS to {output_path}"
        )
    if isinstance(abstract_masters, dict):
        result = GdsMergeResult(
            merged=abstract_masters["merged_masters"], missing=abstract_masters["abstract_masters"]
        )
        _warn_abstract_masters(workspace.logger, result.missing)
        if output_path:
            gds = Path(output_path)
            outcome = _merge_outcome(libraries, result, _file_sha256(gds))
            if outcome.advisory:
                workspace.logger.warning("%s: %s", gds, outcome.advisory)
            evidence = {
                **outcome.to_dict(),
                "merged_masters": result.merged,
                "abstract_masters": result.missing,
                "unmerged_abstract_masters": result.missing,
                "libraries": [str(lib) for lib in libraries],
            }
            if not json_write(gds_merge_metadata_path(gds), evidence):
                raise GdsSaveError(f"Failed to record GDS merge metadata for {gds}")
        return
    if native_merge and isinstance(abstract_masters, list):
        _warn_abstract_masters(workspace.logger, abstract_masters)
        if harden and libraries:
            # Earlier exporters cannot prove which cells were merged.
            gds = Path(output_path)
            if not json_write(
                gds_merge_metadata_path(gds), _merge_outcome([], None, _file_sha256(gds)).to_dict()
            ):
                raise GdsSaveError(f"Failed to record GDS merge metadata for {gds}")
            return
    if (not native_merge or harden) and not merge_pdk_cell_layouts(workspace, step):
        raise GdsSaveError(f"Failed to merge PDK GDS into {output_path}")


def merge_pdk_gds(
    gds_path: str | Path,
    library_paths: Iterable[str | Path],
    logger: Logger | logging.Logger | None = None,
    *,
    macro_cells: Mapping[Path, set[str]] | None = None,
    top_name: str = "",
) -> GdsMergeResult:
    """Replace every ``Master_<cell>`` in ``gds_path`` with the full layout from the libraries.

    Clear LEF pin and obstruction shapes on matched masters while preserving
    abstract boundaries. When top_name is supplied, retain only the used hierarchy.
    """
    import klayout.db as db

    log = logger or logging.getLogger(__name__)
    gds_path = Path(gds_path)
    result = GdsMergeResult()
    resolved_macro_cells = (
        {Path(path).resolve(): cells for path, cells in macro_cells.items()} if macro_cells else {}
    )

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
        lib_path = Path(library_path)
        allowed = resolved_macro_cells.get(lib_path.resolve())
        library = db.Layout()
        library.read(str(lib_path))
        for name in list(pending):
            if allowed is not None and name not in allowed:
                continue
            source = library.cell(name)
            if source is None or source.is_ghost_cell():
                continue
            if allowed is not None and (
                not source.is_top()
                or source.bbox().empty()
                or _has_unresolved_ghost_descendant(library, source)
            ):
                continue
            pending.pop(name)
            master = masters[name]
            for layer_idx in layout.layer_indexes():
                info = layout.get_info(layer_idx)
                if (info.layer, info.datatype) not in _PRESERVED_MASTER_LAYERS:
                    master.shapes(layer_idx).clear()
            master.copy_tree(source)
            result.merged.append(name)

    result.missing = sorted(pending)
    result.instance_counts = {
        name: sum(parent.inst().size() for parent in master.each_parent_inst())
        for name, master in pending.items()
    }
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


def _merge_outcome(
    libraries: list[Path], result: GdsMergeResult | None, gds_sha256: str
) -> GdsMergeOutcome:
    if not libraries or result is None:
        return GdsMergeOutcome(
            "abstract", 0, len(result.missing) if result else 0, gds_sha256, _ABSTRACT_GDS_ADVISORY
        )
    if result.missing:
        if result.merged:
            advisory = (
                f"GDS has {len(result.missing)} unmerged abstract cell master(s)"
                " - not foundry tapeout GDS"
            )
            return GdsMergeOutcome(
                "partial", len(result.merged), len(result.missing), gds_sha256, advisory
            )
        return GdsMergeOutcome(
            "abstract", 0, len(result.missing), gds_sha256, _ABSTRACT_GDS_ADVISORY
        )
    return GdsMergeOutcome("complete", len(result.merged), 0, gds_sha256)


def harden_gds_merge_item(gds_path: Path, display_path: str) -> dict | None:
    """Build the Harden GDS merge warning item, or None when merge verification passes."""
    advisory = harden_gds_merge_advisory(gds_path)
    if not advisory:
        return None
    return ChecklistItem(
        id=HARDEN_GDS_MERGE_ITEM_ID,
        step=StepEnum.HARDEN.value,
        category="quality",
        owner=CheckOwner.CHECKLIST,
        policy=CheckPolicy.WARN,
        state=CheckState.WARNING,
        title="Harden GDS cell layouts",
        summary=advisory,
        evidence=[{"kind": "output", "path": display_path}],
    ).to_record()


def gds_completeness_item(step: str, gds: Path, display_path: str) -> dict | None:
    summary = missing_master_summary(gds_merge_metadata_path(gds))
    if not summary:
        return None
    harden = step == StepEnum.HARDEN.value
    return ChecklistItem(
        id="quality.gds.macro_complete",
        step=step,
        category="quality",
        owner=CheckOwner.CHECKLIST,
        policy=CheckPolicy.BLOCK if harden else CheckPolicy.WARN,
        state=CheckState.FAILED if harden else CheckState.WARNING,
        title="GDS master layouts",
        summary=summary,
        evidence=[{"kind": "output", "path": display_path}],
    ).to_record()


def _harden_gds_evidence_path(items: Iterable[Mapping[str, object]]) -> str | None:
    for item in items:
        if item.get("id") != HARDEN_GDS_ARTIFACT_ITEM_ID:
            continue
        evidence = item.get("evidence")
        if not isinstance(evidence, (list, tuple)):
            continue
        for entry in evidence:
            if isinstance(entry, str) and entry:
                return entry
            if isinstance(entry, Mapping):
                record = dict(entry.items())
                path = record.get("path")
                if isinstance(path, str) and path:
                    return path
    return None


def reconcile_harden_gds_merge_items(
    workspace_root: Path, items: Iterable[Mapping[str, object]]
) -> list[dict]:
    """Re-evaluate the Harden GDS artifact and merge warning against live files."""
    records = [dict(item) for item in items if isinstance(item, Mapping)]
    filtered = [
        item
        for item in records
        if item.get("id") != HARDEN_GDS_MERGE_ITEM_ID
        and not (item.get("id") == "quality.gds.macro_complete" and item.get("step") == "harden")
    ]
    display_path = _harden_gds_evidence_path(filtered)
    if display_path is None:
        return filtered
    candidate = Path(display_path)
    gds_path = candidate if candidate.is_absolute() else workspace_root / candidate
    if not gds_path.is_file() or gds_path.stat().st_size == 0:
        summary = (
            "Expected file is missing." if not gds_path.is_file() else "Expected file is empty."
        )
        for item in filtered:
            if item.get("id") == HARDEN_GDS_ARTIFACT_ITEM_ID:
                item["state"] = CheckState.FAILED.value
                item["blocked"] = True
                item["summary"] = summary
        return filtered
    complete = gds_completeness_item("harden", gds_path, display_path)
    if complete:
        filtered.append(complete)
    live_item = harden_gds_merge_item(gds_path, display_path)
    if live_item is not None:
        filtered.append(live_item)
    return filtered


def merge_pdk_cell_layouts(workspace: Workspace, step: EccStep) -> bool:
    """Fill the abstract cells of the step's GDS with the PDK std-cell/IO/macro layouts.

    Returns False when merging fails or Harden merge metadata cannot be persisted.
    """
    gds_path = Path(step.output.gds) if step.output.gds else None
    if gds_path is None:
        return True
    metadata = gds_merge_metadata_path(gds_path)
    harden = step.name == StepEnum.HARDEN
    if not harden or not gds_path.is_file():
        metadata.unlink(missing_ok=True)
    if not gds_path.is_file():
        return True
    if harden:
        _require_declared_libraries(workspace)
    try:
        base, discovered = workspace_gds_sources(workspace)
        libraries = [*base, *discovered]
        if not libraries and not harden:
            workspace.logger.warning(
                "No PDK GDS libraries configured (pdk.gds); %s keeps abstract cells", gds_path
            )
            return True
        result = (
            merge_pdk_gds(
                gds_path,
                libraries,
                workspace.logger,
                macro_cells=discovered,
                top_name=workspace.design.top_module or workspace.design.name,
            )
            if libraries
            else None
        )
    except Exception as exc:
        if harden:
            from chipcompiler.analysis.diagnostics.origin import tool_error

            raise tool_error(
                "harden.export_failed",
                "gds_merge",
                "harden",
                str(exc),
                {"path": str(gds_path), "reason": "merge_failed"},
                kind="tool_error",
            ) from exc
        workspace.logger.error("Failed to merge PDK GDS into %s: %s", gds_path, exc)
        return False
    if harden or step.name == StepEnum.FILLER:
        outcome = _merge_outcome(libraries, result, _file_sha256(gds_path))
        if outcome.advisory:
            workspace.logger.warning("%s: %s", gds_path, outcome.advisory)
        document = outcome.to_dict()
        if result and result.missing:
            document["unmerged_abstract_masters"] = [
                {"master": name, "instance_count": result.instance_counts.get(name)}
                for name in result.missing
            ]
        if not json_write(metadata, document):
            workspace.logger.error("Failed to record GDS merge outcome in %s", metadata)
            return False
    return True
