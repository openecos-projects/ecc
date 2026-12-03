"""Import a design that ECC-FE handed off into a manifest project.

``ecc-fe handoff`` describes a design that passed the frontend flow in one
file, ``handoff.json``. That file is all this module reads of ECC-FE: the
sources and headers it lists are copied below ``rtl/`` and a filelist that
carries its include directories, defines and parameter overrides is written
beside them. Timing constraints it names become the project's ``design.sdc``
when they are a timing input ECC reads.
"""

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.cli.core.records import warning_record
from chipcompiler.cli.project.config import load_project_config
from chipcompiler.cli.project.rtl_import import (
    RtlImportError,
    pinned_project_import,
    project_root,
    resolve_target_in_root,
)
from chipcompiler.project.manifest import CONFIG_FILENAME
from chipcompiler.utility.filelist import format_filelist_path

HANDOFF_KIND = "ecc-fe-handoff"
HANDOFF_SCHEMA_VERSION = 1
MANIFEST_NAME = "handoff.json"
FILELIST_NAME = "design.f"
CONSTRAINTS_DIR = "constraints"


@dataclass(frozen=True)
class Handoff:
    """What a version 1 handoff manifest says about the design."""

    path: Path
    generator: str
    run: str
    top: str
    clock_port: str | None
    files: tuple[Path, ...]
    headers: tuple[Path, ...]
    incdirs: tuple[Path, ...]
    defines: tuple[str, ...]
    parameters: tuple[str, ...]
    sdc: Path | None


def _parse_handoff_document(manifest: str) -> tuple[Path, dict, dict, dict, dict, dict | None]:
    path = Path(manifest).expanduser().resolve()
    if path.is_dir():
        path = path / MANIFEST_NAME
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RtlImportError(
            "fe_handoff_not_found", "handoff manifest was not found", str(path)
        ) from exc
    except (OSError, ValueError) as exc:
        raise RtlImportError("fe_handoff_invalid", str(exc), str(path)) from exc
    if not isinstance(document, dict) or document.get("kind") != HANDOFF_KIND:
        raise RtlImportError(
            "fe_handoff_invalid", "not a handoff manifest written by ecc-fe", str(path)
        )
    version = document.get("schema_version")
    if version != HANDOFF_SCHEMA_VERSION:
        raise RtlImportError(
            "fe_handoff_unsupported_version",
            f"handoff schema version {version} is not supported "
            f"(this ecc reads version {HANDOFF_SCHEMA_VERSION})",
            str(path),
        )
    try:
        design, rtl, flow = document["design"], document["rtl"], document["flow"]
        # Added to version 1 manifests later: an older one has no constraints.
        sdc = (document.get("constraints") or {}).get("sdc")
        if flow["status"] != "complete":
            reasons = ", ".join(f"{item['step']}: {item['reason']}" for item in flow["blockers"])
            raise RtlImportError(
                "fe_handoff_incomplete",
                f"the frontend flow did not complete ({reasons})",
                str(path),
            )
        if rtl["libdirs"]:
            raise RtlImportError(
                "fe_handoff_unsupported",
                "library directories (-y) cannot be imported; list the library files instead",
                str(rtl["libdirs"][0]),
            )
        # Validate top-level fields eagerly before staging/hashing files.
        _ = (
            document["generator"]["name"],
            document["generator"]["version"],
            document["source"]["run"],
            design["top"],
            design["clock_port"],
            design["parameters"],
            rtl["files"],
            rtl["headers"],
            rtl["incdirs"],
            rtl["defines"],
        )
    except (AttributeError, KeyError, TypeError) as exc:
        raise RtlImportError(
            "fe_handoff_invalid", f"handoff manifest is missing a field: {exc}", str(path)
        ) from exc
    return path, document, design, rtl, flow, sdc


def read_handoff(manifest: str) -> Handoff:
    path, document, design, rtl, _flow, sdc = _parse_handoff_document(manifest)
    try:
        return Handoff(
            path=path,
            generator=f"{document['generator']['name']} {document['generator']['version']}",
            run=str(document["source"]["run"]),
            top=design["top"],
            clock_port=design["clock_port"],
            files=_verified(path.parent, rtl["files"]),
            headers=_verified(path.parent, rtl["headers"]),
            incdirs=tuple((path.parent / entry).resolve() for entry in rtl["incdirs"]),
            defines=tuple(rtl["defines"]),
            parameters=tuple(design["parameters"]),
            sdc=_verified(path.parent, [sdc])[0] if sdc else None,
        )
    except (AttributeError, KeyError, TypeError) as exc:
        raise RtlImportError(
            "fe_handoff_invalid", f"handoff manifest is missing a field: {exc}", str(path)
        ) from exc


def _verified(base: Path, entries: list[dict[str, str]]) -> tuple[Path, ...]:
    """The listed files, each still the content the frontend checked."""
    paths = []
    for entry in entries:
        path = (base / entry["path"]).resolve()
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise RtlImportError(
                "fe_handoff_file_missing", "a file of the handoff was not found", str(path)
            ) from exc
        if digest != entry["sha256"]:
            raise RtlImportError(
                "fe_handoff_file_changed",
                "a file changed after the handoff was written; run ecc-fe handoff again",
                str(path),
            )
        paths.append(path)
    return tuple(paths)


def _stage_verified(
    base: Path,
    entries: list[dict[str, str]],
    stage_root: Path,
    counter: list[int],
) -> tuple[tuple[Path, Path], ...]:
    """Copy each handoff entry once into *stage_root* and verify the staged copy's digest."""
    staged_pairs: list[tuple[Path, Path]] = []
    for entry in entries:
        source_path = (base / entry["path"]).resolve()
        staged = stage_root / f"stage_{counter[0]}"
        counter[0] += 1
        try:
            shutil.copy2(source_path, staged)
            digest = hashlib.sha256(staged.read_bytes()).hexdigest()
        except OSError as exc:
            raise RtlImportError(
                "fe_handoff_file_missing", "a file of the handoff was not found", str(source_path)
            ) from exc
        if digest != entry["sha256"]:
            raise RtlImportError(
                "fe_handoff_file_changed",
                "a file changed after the handoff was written; run ecc-fe handoff again",
                str(source_path),
            )
        staged_pairs.append((source_path, staged))
    return tuple(staged_pairs)


def import_fe_handoff(project_dir: str, manifest: str, *, force: bool = False) -> list[dict]:
    """Import the design of *manifest*; the records of the import, the result last."""
    root = project_root(project_dir)
    path, document, design_doc, rtl_doc, _flow, sdc_entry = _parse_handoff_document(manifest)
    with (
        pinned_project_import(root) as tx,
        tempfile.TemporaryDirectory(prefix="ecc-fe-stage-") as stage_dir,
    ):
        stage_root = Path(stage_dir)
        counter = [0]
        try:
            staged_src_pairs = _stage_verified(path.parent, rtl_doc["files"], stage_root, counter)
            staged_hdr_pairs = _stage_verified(path.parent, rtl_doc["headers"], stage_root, counter)
            staged_sdc_pair = (
                _stage_verified(path.parent, [sdc_entry], stage_root, counter)[0]
                if sdc_entry
                else None
            )
            handoff = Handoff(
                path=path,
                generator=f"{document['generator']['name']} {document['generator']['version']}",
                run=str(document["source"]["run"]),
                top=design_doc["top"],
                clock_port=design_doc["clock_port"],
                files=tuple(src for src, _staged in staged_src_pairs),
                headers=tuple(src for src, _staged in staged_hdr_pairs),
                incdirs=tuple((path.parent / entry).resolve() for entry in rtl_doc["incdirs"]),
                defines=tuple(rtl_doc["defines"]),
                parameters=tuple(design_doc["parameters"]),
                sdc=staged_sdc_pair[0] if staged_sdc_pair is not None else None,
            )
        except (AttributeError, KeyError, TypeError) as exc:
            raise RtlImportError(
                "fe_handoff_invalid", f"handoff manifest is missing a field: {exc}", str(path)
            ) from exc

        if not handoff.files:
            raise RtlImportError(
                "fe_handoff_invalid",
                "handoff manifest lists no source files",
                str(handoff.path),
            )

        rtl_root = root / "rtl"
        staged_inputs = [*staged_src_pairs, *staged_hdr_pairs]
        inputs = handoff.files + handoff.headers
        # An include directory above the inputs keeps its place: the layout starts there.
        holding = [
            directory
            for directory in handoff.incdirs
            if any(directory in item.parents for item in inputs)
        ]
        base = Path(os.path.commonpath([*(item.parent for item in inputs), *holding]))

        def target(item: Path, *, is_dir: bool = False) -> Path:
            rel = item.relative_to(base)
            if rel.is_absolute() or ".." in rel.parts:
                raise RtlImportError(
                    "rtl_path_escape", "import target escapes its project destination", str(item)
                )
            return resolve_target_in_root(
                tx.root_fd, root, rtl_root, rtl_root / rel, item, resolve_leaf_dir=is_dir
            )

        filelist = resolve_target_in_root(
            tx.root_fd, root, rtl_root, rtl_root / FILELIST_NAME, handoff.path
        )
        copied = [(origin, target(origin)) for origin, _staged in staged_inputs]
        staged_input_targets = [(staged, target(origin)) for origin, staged in staged_inputs]
        timing, warnings = _timing_input(root, staged_sdc_pair, root_fd=tx.root_fd)
        include_dirs = [
            target(directory, is_dir=True)
            for directory in handoff.incdirs
            if directory == base or base in directory.parents
        ]
        sources = copied[: len(handoff.files)]
        rtl_entries = [str(destination.relative_to(root)) for _, destination in sources]
        design: dict[str, object] = {
            "rtl": [str(filelist.relative_to(root))],
            "top": handoff.top,
        }
        if handoff.clock_port:
            design["clock_port"] = handoff.clock_port
        if timing:
            design["sdc"] = str(timing[0][1].relative_to(root))

        try:
            lines = [
                f"# Imported from an ECC-FE handoff ({handoff.generator}, run {handoff.run}).",
                *(
                    "+incdir+"
                    + format_filelist_path(os.path.relpath(directory, rtl_root), for_incdir=True)
                    for directory in include_dirs
                ),
                *(f"+define+{define}" for define in handoff.defines),
                *(f"-G {parameter}" for parameter in handoff.parameters),
                *(
                    format_filelist_path(os.path.relpath(destination, rtl_root))
                    for _, destination in sources
                ),
            ]
        except ValueError as exc:
            raise RtlImportError("filelist_invalid", str(exc), str(handoff.path)) from exc

        staged_filelist = stage_root / "filelist"
        try:
            staged_filelist.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError as exc:
            raise RtlImportError("rtl_copy_failed", str(exc), str(filelist)) from exc
        staged_files = [*staged_input_targets, *timing, (staged_filelist, filelist)]

        tx.ensure_targets(
            [(handoff.path, filelist), *copied, *timing],
            force=force,
            directories=include_dirs,
        )
        tx.prepare_config(design)
        tx.register(
            design,
            rtl_entries,
            origin_filelist=str(filelist.relative_to(root)),
            staged_files=staged_files,
            extra_dirs=include_dirs,
            preserve_mode_targets=(filelist,),
            force=force,
        )
        clock_warnings = _clock_warnings(root, handoff.clock_port, root_fd=tx.root_fd)

    result = {
        "project": str(root),
        "status": "rtl_imported",
        "filelist": str(filelist.relative_to(root)),
        "rtl": rtl_entries,
        "include_dirs": [str(item.relative_to(root)) for item in include_dirs] or None,
        "top": handoff.top,
        "clock_port": handoff.clock_port,
        "sdc": design.get("sdc"),
        "handoff": str(handoff.path),
        "frontend": handoff.generator,
    }
    return [*warnings, *clock_warnings, result]


def _timing_input(
    root: Path, staged_sdc: tuple[Path, Path] | None, *, root_fd: int
) -> tuple[list[tuple[Path, Path]], list[dict]]:
    """Where the handed-off constraints go in the project, or why they are left out.

    ECC reads timing constraints as five TOML strings and never as a Tcl
    script. A file in that form is copied from its already-verified staged
    snapshot and becomes ``design.sdc``; any other, an ordinary SDC script
    among them, is not translated: the design is imported without it and
    the project's ``design.sdc`` stays as it was.
    """
    from chipcompiler.data.workspace.sdc_inputs import SdcInputs

    if staged_sdc is None:
        return [], []
    origin_sdc, staged_copy = staged_sdc
    try:
        SdcInputs.from_file(staged_copy)
    except (OSError, ValueError) as exc:
        warning = warning_record(
            "fe_handoff_sdc_not_imported",
            path=str(origin_sdc),
            reason=f"{exc} The project's design.sdc is unchanged.",
        )
        return [], [warning]
    if not origin_sdc.name or origin_sdc.name in (".", "..") or "/" in origin_sdc.name:
        raise RtlImportError(
            "rtl_path_escape", "import target escapes its project destination", str(origin_sdc)
        )
    destination = resolve_target_in_root(
        root_fd, root, root, root / CONSTRAINTS_DIR / origin_sdc.name, origin_sdc
    )
    return [(staged_copy, destination)], []


def _clock_warnings(
    root: Path, clock_port: str | None, *, root_fd: int | None = None
) -> list[dict]:
    """Warn when the project constrains another port than the design's clock.

    A project whose ``design.sdc`` timing input declares the primary clock
    takes the clock port from there, not from ``[design] clock_port``.
    """
    cfg = load_project_config(str(root / CONFIG_FILENAME), dir_fd=root_fd)
    if not clock_port or cfg._timing_input_error or cfg.design_clock_port == clock_port:
        return []
    return [
        warning_record(
            "clock_port_mismatch",
            clock_port=clock_port,
            constrained_port=cfg.design_clock_port,
            timing_input=cfg.design_sdc,
            reason="the timing input declares the primary clock on another port "
            "than the clock of the imported design; edit its primary_clocks",
        )
    ]
