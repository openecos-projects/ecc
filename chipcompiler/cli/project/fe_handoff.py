"""Import a design that ECC-FE handed off into a manifest project.

``ecc-fe handoff`` describes a design that passed the frontend flow in one
file, ``handoff.json``. That file is all this module reads of ECC-FE: the
sources and headers it lists are copied below ``rtl/`` and a filelist that
carries its include directories, defines and parameter overrides is written
beside them. Timing constraints it names become the project's ``design.sdc``
when they are a timing input ECC reads. The project takes the clock port and
the frequency of the design from the manifest, and a design the frontend
found to have no clock is set up to run without one.
"""

import hashlib
import json
import math
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from chipcompiler.cli.core.records import warning_record
from chipcompiler.cli.project.config import ProjectConfig, load_project_config_in_dir
from chipcompiler.cli.project.effective_config import fill_missing_from_base
from chipcompiler.cli.project.rtl_import import (
    HANDOFF_TIMING_KEY,
    LockedRegistrationPlan,
    RtlImportError,
    pinned_project_import,
    project_root,
    resolve_target_in_root,
)
from chipcompiler.cli.project.timing_template import (
    SDC_INPUT_FILENAME,
    SDC_INPUT_TEMPLATE,
    render_timing_template,
)
from chipcompiler.project.records.manifest import (
    CONFIG_FILENAME,
    ManifestError,
    ProjectManifest,
    assemble_config,
    load_manifest_in_dir,
)
from chipcompiler.utility.file import ensure_path_user_rw
from chipcompiler.utility.filelist import format_filelist_path

HANDOFF_KIND = "ecc-fe-handoff"
HANDOFF_SCHEMA_VERSION = 1
MANIFEST_NAME = "handoff.json"
FILELIST_NAME = "design.f"
CONSTRAINTS_DIR = "constraints"
# A port name the timing template can take as it is.
_PLAIN_PORT = re.compile(r"[A-Za-z_]\w*")


@dataclass(frozen=True)
class Handoff:
    """What a version 1 handoff manifest says about the design."""

    path: Path
    generator: str
    run: str
    top: str
    clock_port: str | None
    #: ``parameter`` or ``detected`` with a clock port, ``none`` when the
    #: design has no clock, ``None`` when the frontend could not tell.
    clock_port_source: str | None
    frequency_mhz: float | None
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
            clock_port_source=design.get("clock_port_source"),
            frequency_mhz=_positive(design.get("frequency_mhz")),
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


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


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
            ensure_path_user_rw(staged)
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
                clock_port_source=design_doc.get("clock_port_source"),
                frequency_mhz=_positive(design_doc.get("frequency_mhz")),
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
        if handoff.frequency_mhz is not None:
            design["frequency_mhz"] = handoff.frequency_mhz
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

        setup = _ClockSetup()
        final_design: dict[str, object] = dict(design)

        def prepare_locked(root_fd: int, cfg_stage_dir: Path) -> LockedRegistrationPlan:
            nonlocal setup, final_design
            try:
                project = load_manifest_in_dir(str(root), root_fd)
            except ManifestError as exc:
                raise RtlImportError("invalid_project_manifest", str(exc), str(root)) from exc
            planned_design: dict[str, object] = dict(design)
            previous = project.raw.get(HANDOFF_TIMING_KEY)
            setup = _clock_setup(
                root,
                _project_config_in_dir(project, root_fd=root_fd),
                handoff,
                planned_design,
                previous if isinstance(previous, dict) else {},
                root_fd=root_fd,
            )
            final_design = planned_design
            managed_files: tuple[tuple[Path, Path], ...] = ()
            if setup.template is not None:
                staged_template = cfg_stage_dir / SDC_INPUT_FILENAME
                staged_template.write_text(setup.template[1], encoding="utf-8")
                managed_files = ((staged_template, root / SDC_INPUT_FILENAME),)
            return LockedRegistrationPlan(
                design=planned_design,
                flow=setup.flow,
                handoff_timing=setup.managed,
                managed_files=managed_files,
            )

        tx.register(
            design,
            rtl_entries,
            origin_filelist=str(filelist.relative_to(root)),
            staged_files=staged_files,
            extra_dirs=include_dirs,
            preserve_mode_targets=(filelist,),
            prepare_locked=prepare_locked,
            force=force,
        )

        cfg = _project_config_in_dir(
            load_manifest_in_dir(str(root), tx.root_fd), root_fd=tx.root_fd
        )
        clock_warnings = _clock_warnings(cfg, handoff, compare_frequency=not timing)
    result = {
        "project": str(root),
        "status": "rtl_imported",
        "filelist": str(filelist.relative_to(root)),
        "rtl": rtl_entries,
        "include_dirs": [str(item.relative_to(root)) for item in include_dirs] or None,
        "top": handoff.top,
        "clock_port": handoff.clock_port,
        # The frequency the project runs at: the timing input's when it has one.
        "frequency_mhz": cfg.design_frequency_mhz or None,
        **({"no_clock": True} if setup.no_clock else {}),
        "sdc": final_design.get("sdc"),
        "handoff": str(handoff.path),
        "frontend": handoff.generator,
    }
    return [*warnings, *setup.warnings, *clock_warnings, result]


def _project_config_in_dir(project: ProjectManifest, *, root_fd: int) -> ProjectConfig:
    cfg = load_project_config_in_dir(str(Path(project.project_dir) / CONFIG_FILENAME), root_fd)
    fill_missing_from_base(
        cfg, assemble_config(project, None), project.project_dir, root_fd=root_fd
    )
    return cfg


@dataclass
class _ClockSetup:
    flow: dict[str, bool | None] = field(default_factory=dict)
    managed: dict[str, object] = field(default_factory=dict)
    warnings: list[dict] = field(default_factory=list)
    template: tuple[str, str] | None = None
    no_clock: bool = False


def _clock_setup(
    root: Path,
    cfg: ProjectConfig,
    handoff: Handoff,
    design: dict[str, object],
    previous: dict,
    *,
    root_fd: int,
) -> _ClockSetup:
    """Move setting values owned by an earlier import to the new handoff."""
    has_policy = "flow.no_clock" in cfg._explicit_keys
    owned_no_clock = has_policy and cfg.flow_no_clock is True and previous.get("no_clock") is True
    incoming_timing = "sdc" in design
    template = (
        _managed_template(root, cfg, previous, root_fd=root_fd) if not incoming_timing else None
    )
    setup = _ClockSetup()
    if owned_no_clock:
        setup.managed["no_clock"] = True
    if template is not None and previous.get("template_sha256"):
        setup.managed["template_sha256"] = hashlib.sha256(template.encode()).hexdigest()

    if handoff.clock_port_source == "none" and not incoming_timing:
        if cfg.design_sdc and template is None:
            setup.warnings.append(
                warning_record(
                    "fe_handoff_clockless_timing_input",
                    timing_input=cfg.design_sdc,
                    constrained_port=cfg.design_clock_port,
                    reason="the frontend found no clock in the design, but the timing input "
                    "declares one; to run without a clock, unset design.sdc",
                )
            )
        elif has_policy and cfg.flow_no_clock is not True:
            setup.warnings.append(
                warning_record(
                    "fe_handoff_clock_mode_mismatch",
                    reason="the handoff has no clock. Unset flow.no_clock or set it to true.",
                )
            )
        else:
            design.update(clock_port=None, sdc=None)
            setup.managed.pop("template_sha256", None)
            if not has_policy:
                setup.flow["no_clock"] = True
                setup.managed["no_clock"] = True
            setup.no_clock = True
    elif handoff.clock_port or incoming_timing:
        if owned_no_clock:
            setup.flow["no_clock"] = None
            setup.managed.pop("no_clock")
        elif has_policy and cfg.flow_no_clock is True:
            setup.warnings.append(
                warning_record(
                    "fe_handoff_clock_mode_mismatch",
                    reason="the import has a clock, but flow.no_clock is true; "
                    "unset flow.no_clock to enable the clocked flow",
                )
            )
        port = handoff.clock_port
        if template is not None and port is not None and _PLAIN_PORT.fullmatch(port):
            period = 1000.0 / handoff.frequency_mhz if handoff.frequency_mhz else 10
            updated = render_timing_template(port, period)
            if updated != template:
                setup.template = template, updated
            setup.managed["template_sha256"] = hashlib.sha256(updated.encode()).hexdigest()
    return setup


def _managed_template(
    root: Path, cfg: ProjectConfig, previous: dict, *, root_fd: int
) -> str | None:
    """Recognize the shipped template or text written by the earlier import."""
    if not cfg.design_sdc:
        return None
    try:
        template_st = os.lstat(SDC_INPUT_FILENAME, dir_fd=root_fd)
    except OSError:
        return None
    if stat.S_ISLNK(template_st.st_mode) or not stat.S_ISREG(template_st.st_mode):
        return None
    configured = Path(cfg.design_sdc)
    try:
        if configured.is_absolute():
            if configured.is_relative_to(root):
                rel = configured.relative_to(root)
                configured_st = os.lstat(str(rel), dir_fd=root_fd)
            else:
                configured_st = os.lstat(configured)
        else:
            configured_st = os.lstat(str(configured), dir_fd=root_fd)
        if stat.S_ISLNK(configured_st.st_mode) or not os.path.samestat(configured_st, template_st):
            return None
        fd = os.open(SDC_INPUT_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd)
        with os.fdopen(fd, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, RuntimeError, UnicodeDecodeError):
        return None
    if text == SDC_INPUT_TEMPLATE or (
        hashlib.sha256(text.encode()).hexdigest() == previous.get("template_sha256")
    ):
        return text
    return None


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


def _clock_warnings(cfg, handoff: Handoff, *, compare_frequency: bool) -> list[dict]:
    """Warn when the project's clock may not be the design's.

    A project whose ``design.sdc`` timing input declares the primary clock
    takes the clock port and the frequency from there, not from ``[design]``.
    The frequency is not compared with a timing input that came with the
    handoff: those constraints are the frontend's own statement.
    """
    if cfg._timing_input_error:
        return []
    if handoff.clock_port:
        found = []
        if cfg.design_clock_port != handoff.clock_port:
            found.append(
                warning_record(
                    "clock_port_mismatch",
                    clock_port=handoff.clock_port,
                    constrained_port=cfg.design_clock_port,
                    timing_input=cfg.design_sdc,
                    reason="the timing input declares the primary clock on another port "
                    "than the clock of the imported design; edit its primary_clocks",
                )
            )
        if (
            compare_frequency
            and handoff.frequency_mhz is not None
            and not math.isclose(cfg.design_frequency_mhz, handoff.frequency_mhz, rel_tol=1e-6)
        ):
            found.append(
                warning_record(
                    "fe_handoff_frequency_mismatch",
                    frequency_mhz=handoff.frequency_mhz,
                    constrained_frequency_mhz=cfg.design_frequency_mhz,
                    timing_input=cfg.design_sdc,
                    reason="the timing input declares the primary clock at another frequency "
                    "than the frontend ran the design at; edit -period in its primary_clocks",
                )
            )
        return found
    if handoff.clock_port_source is None and cfg.design_clock_port:
        return [
            warning_record(
                "fe_handoff_clock_unknown",
                constrained_port=cfg.design_clock_port,
                timing_input=cfg.design_sdc,
                reason="the frontend could not tell the clock of the design; check that the "
                "timing input's clock is a port of the top module, or, for a design "
                "without a clock, set flow.no_clock = true and unset design.sdc",
            )
        ]
    return []
