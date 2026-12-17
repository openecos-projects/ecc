"""Export step GDS with PDK layouts and post-process abstract or legacy GDS.

The native EccDB ``GdsDesignExporter`` merges the PDK structures transitively
referenced by the design and emits a single top cell. It uses reusable
``Master_<cell>`` abstracts for masters absent from the PDK libraries.
``merge_pdk_gds`` provides KLayout post-processing for abstract or legacy GDS.
"""

import gzip
import hashlib
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from chipcompiler.data import (
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    EccStep,
    StepEnum,
    Workspace,
)
from chipcompiler.data.pdk import PDK
from chipcompiler.tools.ecc.eccdb_module import EccDbModule, EccModule, eccdb_capability
from chipcompiler.utility import JsonReadError, json_read_strict, json_write
from chipcompiler.utility.log import Logger

_NO_PDK_GDS_WARNING = "No PDK GDS libraries configured (pdk.gds); %s keeps abstract cells"
MASTER_PREFIX = "Master_"
HARDEN_GDS_ARTIFACT_ITEM_ID = "artifact.harden.gds"
HARDEN_GDS_MERGE_ITEM_ID = "quality.harden.gds_merge"
_LEF_SUFFIXES = ("_ecos", "_ant")
_ABSTRACT_GDS_ADVISORY = (
    "Abstract/routing-only GDS (standard-cell and IO GDS not merged) - not foundry tapeout GDS"
)
_MISSING_METADATA_ADVISORY = (
    "Harden GDS merge status was not recorded - cannot verify whether standard-cell and IO GDS"
    " layouts were merged"
)
_UNREADABLE_METADATA_ADVISORY = (
    "Harden GDS merge metadata is unreadable - cannot verify whether standard-cell and IO GDS"
    " layouts were merged"
)
_MISMATCHED_METADATA_ADVISORY = (
    "Harden GDS merge metadata does not match the current GDS file - cannot verify whether"
    " standard-cell and IO GDS layouts were merged"
)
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


def pdk_gds_files(pdk: PDK) -> list[Path]:
    """PDK GDS libraries: configured ``pdk.gds`` when set, else derived from ``pdk.lefs``."""
    if pdk.gds:
        return [Path(path) for path in pdk.gds if Path(path).is_file()]
    return derive_gds_from_lefs(pdk.lefs)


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


def missing_macro_layouts(lefs: Iterable[Path], libraries: Iterable[Path]) -> list[str]:
    """Check names available to stream-out, without loading layout geometry."""
    missing = {name for lef in lefs for name in _block_masters(lef)}
    if not missing:
        return []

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
            break
    return sorted(missing)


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
    from chipcompiler.diagnostics.origin import tool_error

    missing = [str(path) for path in workspace.pdk.gds if not Path(path).is_file()]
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
    libraries = pdk_gds_files(workspace.pdk)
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
        if harden:
            gds = Path(output_path)
            outcome = _merge_outcome(libraries, result, _file_sha256(gds))
            if outcome.advisory:
                workspace.logger.warning("%s: %s", gds, outcome.advisory)
            evidence = {
                **outcome.to_dict(),
                "merged_masters": result.merged,
                "abstract_masters": result.missing,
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
            master = masters[name]
            for layer_idx in layout.layer_indexes():
                info = layout.get_info(layer_idx)
                if (info.layer, info.datatype) not in _PRESERVED_MASTER_LAYERS:
                    master.shapes(layer_idx).clear()
            master.copy_tree(library.cell(name))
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


def gds_merge_metadata_path(gds_path: Path) -> Path:
    return gds_path.with_suffix(".merge.json")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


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


def harden_gds_merge_advisory(gds_path: Path) -> str | None:
    """Return a non-signoff warning for a Harden GDS, or None only for a verified complete merge."""
    metadata = gds_merge_metadata_path(gds_path)
    try:
        document = json_read_strict(metadata)
    except FileNotFoundError:
        return _MISSING_METADATA_ADVISORY
    except (JsonReadError, OSError):
        return _UNREADABLE_METADATA_ADVISORY
    if not isinstance(document, dict):
        return _UNREADABLE_METADATA_ADVISORY
    schema_version = document.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        return _UNREADABLE_METADATA_ADVISORY
    status = document.get("status")
    merged_count = _nonnegative_int(document.get("merged_count"))
    missing_count = _nonnegative_int(document.get("missing_count"))
    recorded_sha = document.get("gds_sha256")
    advisory = document.get("advisory")
    if (
        merged_count is None
        or missing_count is None
        or not isinstance(recorded_sha, str)
        or len(recorded_sha) != 64
        or not isinstance(advisory, str)
    ):
        return _UNREADABLE_METADATA_ADVISORY
    try:
        current_sha = _file_sha256(gds_path)
    except OSError:
        return _UNREADABLE_METADATA_ADVISORY
    if recorded_sha != current_sha:
        return _MISMATCHED_METADATA_ADVISORY
    if status == "complete":
        if missing_count != 0 or advisory != "":
            return _UNREADABLE_METADATA_ADVISORY
        return None
    if status == "partial":
        if merged_count == 0 or missing_count == 0:
            return _UNREADABLE_METADATA_ADVISORY
        return advisory if advisory.strip() else _ABSTRACT_GDS_ADVISORY
    if status == "abstract":
        if merged_count != 0:
            return _UNREADABLE_METADATA_ADVISORY
        return advisory if advisory.strip() else _ABSTRACT_GDS_ADVISORY
    return _UNREADABLE_METADATA_ADVISORY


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
    filtered = [item for item in records if item.get("id") != HARDEN_GDS_MERGE_ITEM_ID]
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
    if metadata is not None:
        _require_declared_libraries(workspace)
    libraries = pdk_gds_files(workspace.pdk)
    if not libraries and metadata is None:
        workspace.logger.warning(
            "No PDK GDS libraries configured (pdk.gds); %s keeps abstract cells", gds_path
        )
        return True
    try:
        result = (
            merge_pdk_gds(
                gds_path,
                libraries,
                workspace.logger,
                top_name=workspace.design.top_module or workspace.design.name,
            )
            if libraries
            else None
        )
    except Exception as exc:
        if harden:
            from chipcompiler.diagnostics.origin import tool_error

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
        if not json_write(metadata, outcome.to_dict()):
            workspace.logger.error("Failed to record GDS merge outcome in %s", metadata)
            return False
    return True
