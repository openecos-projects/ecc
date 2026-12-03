#!/usr/bin/env python

"""``project.json`` manifest support for the CLI.

The manifest is the GUI's project descriptor (schema v1). The CLI reads it
for configuration layering and run discovery, and projects it into
configuration payloads. Write operations (generation, status write-back,
registration) live in chipcompiler.project.manifest_write, which
routes every write through one read-modify-write helper.

This module sits on the CLI startup path (imported by
cli/core/invocation.py): keep module-level imports cheap — no
chipcompiler.data imports here.
"""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "project.json"
CONFIG_FILENAME = "ecc.toml"

PRESET_MANIFEST_RANGE = {
    "syn_sta": ("synthesis", "synthesis"),
    "rtl2gds": ("synthesis", "harden"),
    "synthesis_lec": ("synthesis", "lec@synthesis"),
}


def _flow_position(step_name: str) -> int | None:
    """Range position of a flow step in the rtl2gds chain, or None off the chain.

    An inserted LEC (``lec@cts``) sits right after the step it checks.
    """
    from chipcompiler.rtl2gds import parse_inserted_step
    from chipcompiler.rtl2gds.builder import rtl2gds_step_names

    chain = rtl2gds_step_names()
    inserted = parse_inserted_step(step_name)
    anchor = inserted[1] if inserted is not None else step_name
    if anchor not in chain:
        return None
    return 2 * chain.index(anchor) + (inserted is not None)


def is_manifest_flow_step(step_name: str) -> bool:
    """Whether a project.json range may start or end at *step_name*."""
    return _flow_position(step_name) is not None


def validate_manifest_range(start_step: str, end_step: str) -> tuple[str, str]:
    """Validate a persisted start/end range of rtl2gds flow step names."""
    positions = []
    for step_name, field_name in ((start_step, "start_step"), (end_step, "end_step")):
        position = _flow_position(step_name)
        if position is None:
            raise ManifestError(f"{field_name} is not on the canonical flow chain: {step_name}")
        positions.append(position)
    if positions[0] > positions[1]:
        raise ManifestError(f"flow range is reversed: {start_step} -> {end_step}")
    return start_step, end_step


_WORKSPACE_STATUSES = frozenset(
    {"success", "failed", "running", "in_progress", "not_started", "archived"}
)


class ManifestError(ValueError):
    """Raised when a project.json manifest cannot be used (manifest_invalid)."""


@dataclass(frozen=True)
class ManifestWorkspace:
    workspace_id: str
    workspace_path: str
    start_step: str
    end_step: str
    status: str
    # Declared workspaces[].skip_steps spelling (aliases/duplicates kept);
    # None when the key is absent, () for an explicit empty list. The base
    # layer: an explicit ecc.toml [flow] skip_steps overrides it, like every
    # other key.
    skip_steps: tuple[str, ...] | None = None
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectManifest:
    project_dir: str
    path: str
    project_id: str
    name: str
    design_name: str
    base_design: dict
    objectives: dict
    workspaces: tuple[ManifestWorkspace, ...]
    qor_baseline: dict | None
    raw: dict

    def active_workspaces(self) -> list[ManifestWorkspace]:
        return [w for w in self.workspaces if w.status != "archived"]

    def find_workspace(self, workspace_id: str) -> ManifestWorkspace | None:
        """Match a managed workspace by its declared identifier only."""
        for workspace in self.workspaces:
            if workspace.workspace_id == workspace_id:
                return workspace
        return None

    def nested_workspace(self, directory: str | Path) -> ManifestWorkspace | None:
        """Find a registration whose files would move with this directory."""
        target = Path(directory).resolve()
        for entry in self.workspaces:
            path = Path(entry.workspace_path).resolve()
            if path != target and path.is_relative_to(target):
                return entry
        return None


def _optional_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _record(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _workspace_skip_steps(source: dict, index: int) -> tuple[tuple[str, ...] | None, set[str]]:
    """Validated workspaces[].skip_steps and its canonical step set.

    Returns (declared spelling, canonical skipped values); the declared
    spelling is None when the key is absent. The declared spelling is
    kept verbatim (one normalizer exists, in the skip resolver); only its
    validity is checked here so an invalid value fails the whole manifest
    load before any registration or write.
    """
    if "skip_steps" not in source:
        return None, set()
    from chipcompiler.rtl2gds import resolve_skip_steps

    try:
        canonical = set(resolve_skip_steps({"skip_steps": source["skip_steps"]}))
    except ValueError as exc:
        raise ManifestError(f"workspaces[{index}] {exc}") from None
    return tuple(source["skip_steps"]), canonical


def _normalize_workspace_entry(value: Any, index: int, project_dir: str) -> ManifestWorkspace:
    source = _record(value)
    workspace_id = _optional_str(source.get("workspace_id"))
    workspace_path = _optional_str(source.get("workspace_path"))
    if not workspace_id or not workspace_path:
        raise ManifestError(f"workspaces[{index}] requires workspace_id and workspace_path")
    resolved = Path(workspace_path)
    relative_path = not resolved.is_absolute()
    if relative_path:
        resolved = Path(project_dir) / resolved
    try:
        canonical = resolved.resolve()
        if relative_path:
            canonical.relative_to(Path(project_dir).resolve())
    except ValueError:
        raise ManifestError(
            f"workspaces[{index}] workspace_path escapes the project root: {workspace_path}"
        ) from None
    except RuntimeError as exc:
        # e.g. a symlink loop inside the spelled path: invalid manifest
        # input, never a traceback.
        raise ManifestError(
            f"workspaces[{index}] workspace_path cannot be resolved: {workspace_path}"
        ) from exc
    project = Path(project_dir).resolve()
    if canonical in (project, project / "runs") or project.is_relative_to(canonical):
        raise ManifestError(
            f"workspaces[{index}] workspace_path is a protected project path: {workspace_path}"
        )
    status = source.get("status")
    if not isinstance(status, str) or status not in _WORKSPACE_STATUSES:
        status = "not_started"
    declared_skip, skipped = _workspace_skip_steps(source, index)
    start_step = _optional_str(source.get("start_step")) or "synthesis"
    end_step = _optional_str(source.get("end_step")) or "harden"
    try:
        start_step, end_step = validate_manifest_range(start_step, end_step)
    except ManifestError as exc:
        raise ManifestError(f"workspaces[{index}] {exc}") from None
    for step_name, field_name in ((start_step, "start_step"), (end_step, "end_step")):
        if step_name in skipped:
            raise ManifestError(
                f"workspaces[{index}] {field_name} {step_name!r} is skipped by skip_steps "
                f"and cannot bound the flow range"
            )
    return ManifestWorkspace(
        workspace_id=workspace_id,
        workspace_path=str(canonical),
        start_step=start_step,
        end_step=end_step,
        status=status,
        skip_steps=declared_skip,
        raw=dict(source),
    )


def _validate_mpc(value: Any) -> None:
    """Mirror the GUI parser's mpc rules: null or a well-formed MPC record."""
    if value is None:
        return
    source = _record(value)
    if not source:
        raise ManifestError("invalid project manifest: mpc must be an object or null")
    resource_id = _optional_str(source.get("resource_id"))
    if not resource_id.startswith("mpc:") or len(resource_id) == 4:
        raise ManifestError("invalid project manifest: mpc.resource_id must be an MPC id")
    for field_name in ("display_name", "installed_version", "path", "spec_path"):
        if not _optional_str(source.get(field_name)):
            raise ManifestError(f"invalid project manifest: mpc.{field_name} is required")
    mpc_path = source["path"].rstrip("/")
    if source["spec_path"] != f"{mpc_path}/spec/spec.json.in":
        raise ManifestError(
            "invalid project manifest: mpc.spec_path must reference spec/spec.json.in"
        )
    design = _record(source.get("design"))
    index = design.get("index")
    if (
        not design
        or isinstance(index, bool)  # a JSON boolean is not an index (True == 1 in Python)
        or not isinstance(index, (int, float))
        # The GUI accepts integral numbers (0.0). is_integer() applies to
        # floats only: float(huge_int) raises OverflowError, and ints are
        # integral by construction.
        or (isinstance(index, float) and not index.is_integer())
        or index < 0
        or not _optional_str(design.get("design_name"))
    ):
        raise ManifestError(
            "invalid project manifest: mpc.design requires a non-negative index and design_name"
        )
    if not isinstance(source.get("core_template"), dict):
        raise ManifestError("invalid project manifest: mpc.core_template must be an object")


def load_manifest_in_dir(project_dir: str, root_fd: int) -> ProjectManifest:
    """Load and normalize ``project.json`` directly from an already-guarded *root_fd*."""
    path = os.path.join(project_dir, MANIFEST_FILENAME)
    try:
        fd = os.open(MANIFEST_FILENAME, os.O_RDONLY, dir_fd=root_fd)
        with os.fdopen(fd, "rb") as handle:
            raw_bytes = handle.read()
        source = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ManifestError(f"invalid project manifest: {path}: {exc}") from exc
    return _normalize_manifest_document(source, project_dir, path)


def load_manifest(
    project_dir: str, *, dir_fd: int | None = None, blocking: bool = True
) -> ProjectManifest:
    """Load and tolerantly normalize ``<project_dir>/project.json``.

    Mirrors the GUI parser's contract: schema_version 1 and a workspaces
    array are required, everything else is default-filled. Raises
    ManifestError on parse failure, root_path mismatch, or a relative workspace
    path that escapes the project root. Absolute workspace paths may be external.
    """
    from chipcompiler.project.import_journal import run_project_read_consistent

    path = os.path.join(project_dir, MANIFEST_FILENAME)
    try:
        return run_project_read_consistent(
            project_dir,
            lambda root_fd: load_manifest_in_dir(project_dir, root_fd),
            dir_fd=dir_fd,
            blocking=blocking,
        )
    except BlockingIOError:
        raise
    except ManifestError:
        raise
    except OSError as exc:
        raise ManifestError(f"invalid project manifest: {path}: {exc}") from exc


def _normalize_manifest_document(source: object, project_dir: str, path: str) -> ProjectManifest:
    if not isinstance(source, dict):
        raise ManifestError(f"invalid project manifest: {path}: top level must be an object")
    schema_version = source.get("schema_version")
    # A JSON boolean is not the schema version (True == 1 in Python); the
    # GUI parser rejects it, and the CLI must not open what the GUI cannot.
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ManifestError("invalid project manifest: schema_version 1 is required")
    raw_workspaces = source.get("workspaces")
    if not isinstance(raw_workspaces, list):
        raise ManifestError("invalid project manifest: workspaces must be an array")

    root_path = _optional_str(source.get("root_path"))
    if not root_path:
        raise ManifestError("invalid project manifest: root_path is required")
    if os.path.realpath(root_path) != os.path.realpath(project_dir):
        raise ManifestError(
            f"invalid project manifest: root_path {root_path} does not match {project_dir}"
        )
    design_name = _optional_str(source.get("design_name"))
    if not design_name:
        raise ManifestError("invalid project manifest: design_name is required")

    name = _optional_str(source.get("name")) or os.path.basename(project_dir) or "project"
    base_design = _record(source.get("base_design"))
    # Mirror the GUI parser: primary defaults to "timing", directions keep
    # only maximize/minimize entries from the source (no default fill).
    objectives_raw = _record(source.get("objectives"))
    objectives = dict(objectives_raw)
    objectives["primary"] = _optional_str(objectives_raw.get("primary")) or "timing"
    objectives["directions"] = {
        key: value
        for key, value in _record(objectives_raw.get("directions")).items()
        if value in ("maximize", "minimize")
    }
    qor_baseline_raw = _record(source.get("qor_baseline"))
    qor_baseline = None
    if _optional_str(qor_baseline_raw.get("workspace_id")):
        qor_baseline = {
            "workspace_id": qor_baseline_raw["workspace_id"],
            "reason": _optional_str(qor_baseline_raw.get("reason")) or "Project QoR baseline",
        }

    _validate_mpc(source.get("mpc"))
    workspaces = tuple(
        _normalize_workspace_entry(entry, index, project_dir)
        for index, entry in enumerate(raw_workspaces)
    )
    active_ids: set[str] = set()
    active_paths: set[str] = set()
    for workspace in workspaces:
        if workspace.status == "archived":
            continue
        if workspace.workspace_id in active_ids:
            raise ManifestError(
                f"invalid project manifest: duplicate active workspace_id "
                f"{workspace.workspace_id!r}"
            )
        if workspace.workspace_path in active_paths:
            raise ManifestError(
                f"invalid project manifest: duplicate active workspace_path "
                f"{workspace.workspace_path!r}"
            )
        active_ids.add(workspace.workspace_id)
        active_paths.add(workspace.workspace_path)

    return ProjectManifest(
        project_dir=project_dir,
        path=path,
        project_id=_optional_str(source.get("project_id")) or f"proj_{_slugify(name)}",
        name=name,
        design_name=design_name,
        base_design=base_design,
        objectives=objectives,
        workspaces=workspaces,
        qor_baseline=qor_baseline,
        raw=source,
    )


def find_manifest(project_dir: str) -> str | None:
    """The manifest path when the entry lexically exists.

    Lexical presence, not readability: a directory, symlink loop, or
    dangling symlink still counts as PRESENT so ``load_manifest`` fails
    loud (manifest_invalid) instead of silently demoting the project to
    the virgin or legacy layout.
    """
    path = os.path.join(project_dir, MANIFEST_FILENAME)
    return path if os.path.lexists(path) else None


def has_legacy_runs_layout(project_dir: str) -> bool:
    runs_dir = os.path.join(project_dir, "runs")
    if not os.path.isdir(runs_dir):
        return False
    try:
        return any(os.path.isdir(os.path.join(runs_dir, entry)) for entry in os.listdir(runs_dir))
    except OSError:
        return False


def classify_project(project_dir: str) -> str:
    """Classify a project directory: manifest | legacy | virgin."""
    if find_manifest(project_dir) is not None:
        return "manifest"
    if has_legacy_runs_layout(project_dir):
        return "legacy"
    return "virgin"


def assemble_config(manifest: ProjectManifest, workspace: ManifestWorkspace | None) -> dict:
    """Flatten the manifest's design identity and sources (lowest precedence layer).

    The manifest carries no tunable parameters: those live in ecc.toml and in
    each workspace's params.toml. ``workspace`` is accepted for call-site
    symmetry with the flow-range lookup and does not affect the result.
    """
    rtl_list = manifest.base_design.get("rtl_list")
    if not isinstance(rtl_list, list):
        rtl_list = []
    return {
        "pdk": _optional_str(manifest.base_design.get("pdk")),
        "pdk_root": _optional_str(manifest.base_design.get("pdk_root")),
        "design_name": manifest.design_name,
        "top_module": _optional_str(manifest.base_design.get("top_module")),
        "clock": _optional_str(manifest.base_design.get("clock")),
        "rtl_list": [item for item in rtl_list if isinstance(item, str)],
        "origin_verilog": _optional_str(manifest.base_design.get("origin_verilog")),
        "origin_def": _optional_str(manifest.base_design.get("origin_def")),
        "netlist": _optional_str(manifest.base_design.get("netlist")),
        "golden_netlist": _optional_str(manifest.base_design.get("golden_netlist")),
        "sdc": _optional_str(manifest.base_design.get("sdc")),
        "spef": _optional_str(manifest.base_design.get("spef")),
        "frequency_mhz": _manifest_frequency(manifest.base_design),
    }


def _manifest_frequency(base_design: dict[str, Any]) -> object:
    """The declared clock frequency, raw (validated by the config layer).

    ``base_design.frequency_mhz`` is canonical. Manifests written before it
    existed carried the value only as ``base_design.parameters.frequency_max``;
    that spelling is read as a fallback and never written.
    """
    declared = base_design.get("frequency_mhz")
    if declared is not None:
        return declared
    legacy: object = base_design.get("parameters")
    return legacy.get("frequency_max") if isinstance(legacy, dict) else None


def base_design_from_config(cfg, pdk_root: str) -> dict:
    """The base_design document for a generated manifest.

    Identity and sources come from the ecc.toml-resolved config with the
    DECLARED project source spellings preserved: ``rtl_list`` verbatim,
    and ``origin_verilog`` when the single source is plain RTL (empty for
    a filelist source; the document builder drops empty keys). Shared by
    every manifest writer so their generated documents cannot drift.
    """
    from chipcompiler.utility.filelist import FILELIST_SUFFIXES

    first_rtl = cfg.design_rtl[0] if cfg.design_rtl else ""
    suffix = os.path.splitext(first_rtl)[1].lower()
    origin_verilog = first_rtl if first_rtl and suffix not in FILELIST_SUFFIXES else ""
    return {
        "pdk": cfg.pdk_name,
        "pdk_root": pdk_root,
        "top_module": cfg.design_top,
        "clock": cfg.design_clock_port,
        "rtl_list": cfg.design_rtl,
        "origin_verilog": cfg.design_rtl[0] if origin_verilog else "",
        "origin_def": cfg.design_def,
        "netlist": cfg.design_netlist,
        "golden_netlist": cfg.design_golden_netlist,
        "sdc": cfg.design_sdc,
        "spef": cfg.design_spef,
        "frequency_mhz": cfg.design_frequency_mhz,
    }


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    return slug or "project"
