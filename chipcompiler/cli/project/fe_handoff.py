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
import tempfile
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.cli.core.records import warning_record
from chipcompiler.cli.project.config import load_project_config
from chipcompiler.cli.project.rtl_import import (
    RtlImportError,
    contained_target,
    ensure_targets_available,
    prepare_rtl_config,
    project_root,
    register_rtl,
)
from chipcompiler.project.manifest import CONFIG_FILENAME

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


def read_handoff(manifest: str) -> Handoff:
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


def import_fe_handoff(project_dir: str, manifest: str, *, force: bool = False) -> list[dict]:
    """Import the design of *manifest*; the records of the import, the result last."""
    root = project_root(project_dir)
    handoff = read_handoff(manifest)
    if not handoff.files:
        raise RtlImportError(
            "fe_handoff_invalid", "handoff manifest lists no source files", str(handoff.path)
        )

    rtl_root = root / "rtl"
    inputs = handoff.files + handoff.headers
    # An include directory above the inputs keeps its place: the layout starts there.
    holding = [
        directory
        for directory in handoff.incdirs
        if any(directory in path.parents for path in inputs)
    ]
    base = Path(os.path.commonpath([*(path.parent for path in inputs), *holding]))

    def target(path: Path) -> Path:
        return contained_target(rtl_root / path.relative_to(base), rtl_root, path)

    filelist = contained_target(rtl_root / FILELIST_NAME, rtl_root, handoff.path)
    copied = [(path, target(path)) for path in inputs]
    timing, warnings = _timing_input(root, handoff.sdc)
    include_dirs = [
        target(directory)
        for directory in handoff.incdirs
        if directory == base or base in directory.parents
    ]
    ensure_targets_available(
        [(handoff.path, filelist), *copied, *timing],
        force=force,
        directories=include_dirs,
        project_root=root,
    )
    sources = copied[: len(handoff.files)]
    rtl_entries = [str(destination.relative_to(root)) for _, destination in sources]
    design: dict[str, object] = {"rtl": [str(filelist.relative_to(root))], "top": handoff.top}
    if handoff.clock_port:
        design["clock_port"] = handoff.clock_port
    if handoff.frequency_mhz is not None:
        design["frequency_mhz"] = handoff.frequency_mhz
    if timing:
        design["sdc"] = str(timing[0][1].relative_to(root))
    prepare_rtl_config(root, design)

    lines = [
        f"# Imported from an ECC-FE handoff ({handoff.generator}, run {handoff.run}).",
        *(f"+incdir+{os.path.relpath(directory, rtl_root)}" for directory in include_dirs),
        *(f"+define+{define}" for define in handoff.defines),
        *(f"-G {parameter}" for parameter in handoff.parameters),
        *(os.path.relpath(destination, rtl_root) for _, destination in sources),
    ]
    with tempfile.TemporaryDirectory(prefix="ecc-fe-stage-") as stage_dir:
        stage_root = Path(stage_dir)
        staged_files: list[tuple[Path, Path]] = []
        for index, (source, destination) in enumerate([*copied, *timing]):
            staged = stage_root / f"stage_{index}"
            shutil.copy2(source, staged)
            staged_files.append((staged, destination))
        staged_filelist = stage_root / "filelist"
        staged_filelist.write_text("\n".join(lines) + "\n", encoding="utf-8")
        staged_files.append((staged_filelist, filelist))

        register_rtl(
            root,
            design,
            rtl_entries,
            origin_filelist=str(filelist.relative_to(root)),
            staged_files=staged_files,
            extra_dirs=include_dirs,
            preserve_mode_targets=(filelist,),
            force=force,
        )

    no_clock, setup_warnings = False, []
    if handoff.clock_port_source == "none" and not timing:
        no_clock, setup_warnings = _set_up_without_clock(root)
    elif handoff.clock_port and not timing:
        _follow_handoff_clock(root, handoff)
    cfg = load_project_config(str(root / CONFIG_FILENAME))
    result = {
        "project": str(root),
        "status": "rtl_imported",
        "filelist": str(filelist.relative_to(root)),
        "rtl": rtl_entries,
        "include_dirs": [str(path.relative_to(root)) for path in include_dirs] or None,
        "top": handoff.top,
        "clock_port": handoff.clock_port,
        # The frequency the project runs at: the timing input's when it has one.
        "frequency_mhz": cfg.design_frequency_mhz or None,
        **({"no_clock": True} if no_clock else {}),
        "sdc": design.get("sdc"),
        "handoff": str(handoff.path),
        "frontend": handoff.generator,
    }
    clock_warnings = _clock_warnings(cfg, handoff, compare_frequency=not timing)
    return [*warnings, *setup_warnings, *clock_warnings, result]


def _follow_handoff_clock(root: Path, handoff: Handoff) -> None:
    """Point an unedited ``ecc init`` timing template at the handed-off clock.

    The template declares ``clk`` at 10 ns, and a timing input supplies the
    project's clock port and frequency in place of ``[design]``. While the
    file is unedited it takes both from the manifest. An edited timing input
    is the user's and is left alone; ``_clock_warnings`` reports a difference.
    """
    from chipcompiler.cli.project.timing_template import (
        SDC_INPUT_TEMPLATE,
        render_timing_template,
    )

    cfg = load_project_config(str(root / CONFIG_FILENAME))
    port = handoff.clock_port
    if not cfg.design_sdc or port is None or not _PLAIN_PORT.fullmatch(port):
        return
    try:
        path = contained_target(root / cfg.design_sdc, root, handoff.path)
        if path.read_text(encoding="utf-8") != SDC_INPUT_TEMPLATE:
            return
        period = 1000.0 / handoff.frequency_mhz if handoff.frequency_mhz else 10
        path.write_text(render_timing_template(port, period), encoding="utf-8")
    except (OSError, RtlImportError):
        return


def _set_up_without_clock(root: Path) -> tuple[bool, list[dict]]:
    """Set the project up for a design the frontend found to have no clock.

    ``ecc init`` points ``design.sdc`` at a template whose primary clock is
    ``clk``. While that file is unedited it is dropped, so the project runs in
    no-clock mode. An edited timing input is the user's: it is kept, and a
    warning says why the project still has a clock. Like ``ecc project set``,
    the edit skips full project validation: an import may come before
    ``ecc pdk set-root``.
    """
    from chipcompiler.cli.project.project_application import (
        ProjectApplicationError,
        apply_project,
    )
    from chipcompiler.cli.project.timing_template import SDC_INPUT_TEMPLATE
    from chipcompiler.project.manifest import ManifestError

    cfg = load_project_config(str(root / CONFIG_FILENAME))
    unsets: tuple[str, ...] = ()
    if cfg.design_sdc:
        try:
            unedited = (root / cfg.design_sdc).read_text(encoding="utf-8") == SDC_INPUT_TEMPLATE
        except OSError:
            unedited = False
        if not unedited:
            return False, [
                warning_record(
                    "fe_handoff_clockless_timing_input",
                    timing_input=cfg.design_sdc,
                    constrained_port=cfg.design_clock_port,
                    reason="the frontend found no clock in the design, but the timing input "
                    "declares one; to run without a clock, unset design.sdc",
                )
            ]
        unsets = ("design.sdc",)
    try:
        apply_project(
            root,
            sets=("flow.no_clock=true",),
            unsets=unsets,
            add_rtl=(),
            remove_rtl=(),
            validate=False,
        )
    except (ManifestError, ProjectApplicationError) as exc:
        return False, [
            warning_record(
                "fe_handoff_no_clock_not_set",
                reason=f"the frontend found no clock in the design, but the project could not "
                f"be set up without one ({exc}); set flow.no_clock = true and unset design.sdc",
            )
        ]
    return True, []


def _timing_input(root: Path, sdc: Path | None) -> tuple[list[tuple[Path, Path]], list[dict]]:
    """Where the handed-off constraints go in the project, or why they are left out.

    ECC reads timing constraints as five TOML strings and never as a Tcl
    script. A file in that form is copied and becomes ``design.sdc``; any
    other, an ordinary SDC script among them, is not translated: the design
    is imported without it and the project's ``design.sdc`` stays as it was.
    """
    from chipcompiler.data.workspace.sdc_inputs import SdcInputs

    if sdc is None:
        return [], []
    try:
        SdcInputs.from_file(sdc)
    except (OSError, ValueError) as exc:
        warning = warning_record(
            "fe_handoff_sdc_not_imported",
            path=str(sdc),
            reason=f"{exc} The project's design.sdc is unchanged.",
        )
        return [], [warning]
    destination = contained_target(root / CONSTRAINTS_DIR / sdc.name, root, sdc)
    return [(sdc, destination)], []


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
