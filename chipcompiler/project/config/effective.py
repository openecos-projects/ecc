#!/usr/bin/env python

"""Resolve manifest and ecc.toml declarations for project commands."""

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeGuard

from chipcompiler.diagnostics.core.catalog import warning_record
from chipcompiler.project.flow.manifest import (
    attach_insert_steps,
    declared_insert_steps,
    entry_flow_config,
    manifest_synthesis_lec,
)
from chipcompiler.project.flow.selection import attach_klayout_signoff
from chipcompiler.project.records.manifest import (
    PRESET_MANIFEST_RANGE,
    ManifestError,
    assemble_config,
    load_manifest_in_dir,
)

if TYPE_CHECKING:
    from chipcompiler.project.config import ProjectConfig


class ConfigResolutionError(ValueError):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def _resolve_entry(manifest, run_name: str | None):
    """The declared workspace for a run id; auto-selects a single active one."""
    if run_name is not None:
        return manifest.find_workspace(run_name)
    active = manifest.active_workspaces()
    return active[0] if len(active) == 1 else None


def declared_skip_steps(entry, cfg) -> object:
    """The declared skip policy: ecc.toml wins over the project.json entry.

    Same precedence direction as every other key — the manifest entry is
    the base layer and an explicit ecc.toml value overrides it. None means
    neither surface declared a policy (the code default applies downstream);
    [] is an explicit run-everything. Non-list declarations ride along
    unchanged so downstream validation reports the real type error.
    """
    if "flow.skip_steps" in getattr(cfg, "_explicit_keys", frozenset()):
        raw = getattr(cfg, "flow_skip_steps", None)
        return list(raw) if isinstance(raw, (list, tuple)) else raw
    if entry is not None and getattr(entry, "skip_steps", None) is not None:
        raw_entry = entry.skip_steps
        return list(raw_entry) if isinstance(raw_entry, (list, tuple)) else raw_entry
    return None


def skip_steps_shadow_warning(entry, cfg) -> dict | None:
    """The skip_steps_shadowed warning when both surfaces declare the policy
    with different effective values.

    Only an explicit ecc.toml declaration can shadow the manifest entry (the
    base layer), and only a genuinely different policy: alias spellings and
    list order normalize away before comparison.
    """
    if entry is None or "flow.skip_steps" not in getattr(cfg, "_explicit_keys", frozenset()):
        return None
    manifest_value = getattr(entry, "skip_steps", None)
    if manifest_value is None:
        return None
    from chipcompiler.data.flow.selection import resolve_skip_steps
    from chipcompiler.project.config import ProjectNoClockDecisionResolver

    resolver = ProjectNoClockDecisionResolver(cfg)
    policy = resolver.flow_config()
    materials = resolver.materials()

    def effective(skip_steps) -> tuple[str, ...]:
        value = list(skip_steps) if isinstance(skip_steps, (list, tuple)) else skip_steps
        return resolve_skip_steps({**policy, "skip_steps": value}, materials=materials)

    try:
        toml_effective = effective(cfg.flow_skip_steps)
        manifest_effective = effective(manifest_value)
    except (ValueError, TypeError):
        # An invalid list or no-clock declaration shadows nothing; config
        # validation reports it through the canonical resolver.
        return None
    if toml_effective == manifest_effective:
        return None
    return warning_record(
        "skip_steps_shadowed",
        effective_source="ecc.toml",
        shadowed_source="project.json",
        reason="ecc.toml [flow] skip_steps overrides the project.json workspace entry; "
        "remove the ecc.toml key to let the project.json entry apply",
    )


def _attach_skip_steps(flow_config: dict | None, skip_steps: object) -> dict | None:
    """Carry a declared skip policy on the flow config (policy-only when
    the config selects no steps)."""
    return _attach_flow_key(flow_config, "skip_steps", skip_steps)


def _attach_lec_engine(flow_config: dict | None, lec_engine: str | None) -> dict | None:
    """Carry a declared LEC engine on the flow config (policy-only when the
    config selects no steps)."""
    return _attach_flow_key(flow_config, "lec_engine", lec_engine)


def _attach_flow_key(flow_config: dict | None, key: str, value) -> dict | None:
    if value is None:
        return flow_config
    flow_config = dict(flow_config or {})
    flow_config[key] = value
    return flow_config


def _attach_no_clock(
    flow_config: dict | None, *, no_clock_decision, declared: bool = False
) -> dict | None:
    """Carry enabled and explicitly disabled no-clock policy.

    Inference is materialized before workspace creation, while explicit false
    must survive to prevent a later empty-clock reload from enabling it.
    """
    if no_clock_decision.enabled:
        return _attach_flow_key(flow_config, "no_clock", value=True)
    if declared:
        return _attach_flow_key(flow_config, "no_clock", value=False)
    return flow_config


def attach_project_no_clock(flow_config: dict | None, cfg) -> dict | None:
    """Attach the project's effective decision without raising on bad input.

    Validation owns the structured error. An invalid declared flag rides along
    in its raw form so every subsequent resolver rejects it consistently; an
    invalid inference material is likewise reported by project validation.
    """
    from chipcompiler.project.config import ProjectNoClockDecisionResolver

    resolver = ProjectNoClockDecisionResolver(cfg)
    try:
        decision = resolver.resolve()
    except ValueError:
        if resolver.declared:
            return _attach_flow_key(flow_config, "no_clock", cfg.flow_no_clock)
        return flow_config
    return _attach_no_clock(flow_config, no_clock_decision=decision, declared=resolver.declared)


def declared_lec_engine(cfg) -> str | None:
    """The declared [flow] lec_engine spelling; None when the key is absent."""
    if "flow.lec_engine" in getattr(cfg, "_explicit_keys", frozenset()):
        return cfg.flow_lec_engine
    return None


def flow_config_selects_steps(flow_config: object) -> TypeGuard[dict]:
    """Whether a flow config names steps (a range or explicit selection).

    A policy-only config (just ``skip_steps``) selects nothing: it must
    not satisfy a flow-target requirement nor trigger range preflight.
    """
    if not isinstance(flow_config, dict):
        return False
    return bool(flow_config.get("start_step")) or bool(flow_config.get("steps"))


def resolve_effective_config(
    project_dir: str,
    run_name: str | None,
    cfg: "ProjectConfig | None",
    *,
    blocking: bool = True,
    config_error: str | None = None,
    can_reload: bool = True,
) -> "tuple[ProjectConfig, dict[str, Any] | None, list[dict[str, Any]]]":
    """Build the effective config for a manifest-backed project."""
    from chipcompiler.project import config as cfg_mod
    from chipcompiler.project.records.import_journal import run_project_read_consistent

    def _load(root_fd: int):
        mf = load_manifest_in_dir(project_dir, root_fd)
        ent = _resolve_entry(mf, run_name)
        asm = assemble_config(mf, ent)
        cur_cfg = cfg
        if can_reload:
            try:
                cur_cfg = cfg_mod.reload_project_config_in_dir(project_dir, cur_cfg, root_fd)
            except cfg_mod.ConfigUnreadableError as exc:
                raise ConfigResolutionError("config_error", str(exc)) from exc
        elif cur_cfg is None and config_error:
            raise ConfigResolutionError("config_error", config_error)
        if cur_cfg is None:
            return mf, ent, asm, *_manifest_only_config(project_dir, asm, ent, root_fd=root_fd)
        fill_missing_from_base(cur_cfg, asm, project_dir, root_fd=root_fd)
        flow = (
            entry_flow_config(ent) if ent and "flow.preset" not in cur_cfg._explicit_keys else None
        )
        return mf, ent, asm, cur_cfg, flow

    try:
        loaded = run_project_read_consistent(project_dir, _load, blocking=blocking)
    except BlockingIOError:
        raise
    except (ManifestError, OSError) as exc:
        raise ConfigResolutionError("manifest_invalid", str(exc)) from exc
    manifest, entry, assembled, cfg, flow_config = loaded

    # skip_steps follows the common precedence: explicit ecc.toml wins over manifest.
    declared = declared_skip_steps(entry, cfg)
    flow_config = _attach_skip_steps(flow_config, declared)
    flow_config = _attach_lec_engine(flow_config, declared_lec_engine(cfg))
    flow_config = attach_project_no_clock(flow_config, cfg)
    flow_config = attach_klayout_signoff(flow_config, cfg)
    flow_config = attach_insert_steps(flow_config, manifest_synthesis_lec(entry, cfg))
    flow_config = attach_insert_steps(flow_config, declared_insert_steps(cfg))
    if declared is not None:
        cfg._skip_steps_source = (
            "ecc.toml" if "flow.skip_steps" in cfg._explicit_keys else "project.json"
        )

    warnings = [w for w in (skip_steps_shadow_warning(entry, cfg),) if w is not None]
    if diverging := layer_divergences(cfg, assembled, entry):
        warnings.append(
            warning_record(
                "config_layer_diverged",
                keys=diverging,
                reason="ecc.toml values override different project.json base values",
            )
        )
    return (cfg, flow_config, warnings)


def _manifest_only_config(project_dir, assembled, entry, *, root_fd: int | None = None):
    """Build a ProjectConfig from the manifest alone (no ecc.toml)."""
    from chipcompiler.project.config import ProjectConfig

    cfg = ProjectConfig(
        design_name=assembled["design_name"],
        design_top=assembled["top_module"],
        design_rtl=_source_rtl(assembled),
        design_netlist=_source_path(assembled, "netlist", project_dir),
        design_golden_netlist=_source_path(assembled, "golden_netlist", project_dir),
        design_def=_source_origin_def(assembled, project_dir),
        design_sdc=_source_path(assembled, "sdc", project_dir),
        design_spef=_source_path(assembled, "spef", project_dir),
        design_clock_port=assembled["clock"],
        design_frequency_mhz=_assembled_frequency(assembled),
        pdk_name=assembled["pdk"],
        pdk_root=assembled["pdk_root"],
        flow_preset="rtl2gds",  # inert: the entry range drives the created range
        project_dir=project_dir,
    )
    cfg.params_overrides = {}
    cfg.manifest_driven = True
    cfg.manifest_origin_def = _source_origin_def(assembled, project_dir)
    cfg._clock_material = assembled["clock"]

    from chipcompiler.project.inputs.timing import resolve_timing_input_metadata

    resolve_timing_input_metadata(cfg, root_fd=root_fd)

    flow_config = None if entry is None else entry_flow_config(entry)
    return (cfg, flow_config)


def _source_rtl(assembled: dict) -> list[str]:
    """The RTL sources for the effective config (rtl_list, else origin_verilog)."""
    rtl = list(assembled["rtl_list"])
    if not rtl and assembled["origin_verilog"]:
        rtl = [assembled["origin_verilog"]]
    return rtl


def _source_origin_def(assembled: dict, project_dir: str) -> str:
    """The base_design origin DEF; relative spellings resolve against the
    project root (create_workspace resolves paths against the process cwd),
    absolute spellings pass through unchanged."""
    value = assembled.get("origin_def") or ""
    if not value or os.path.isabs(value):
        return value
    return os.path.normpath(os.path.join(project_dir, value))


def _source_path(assembled: dict, key: str, project_dir: str) -> str:
    value = assembled.get(key) or ""
    if not value or os.path.isabs(value):
        return value
    return os.path.normpath(os.path.join(project_dir, value))


def _assembled_frequency(assembled: Mapping[str, object]) -> float:
    """The manifest layer's frequency_mhz as a float (0.0 when absent/invalid)."""
    declared = assembled.get("frequency_mhz")
    if isinstance(declared, bool) or not isinstance(declared, int | float | str):
        return 0.0
    try:
        return float(declared or 0)
    except (ValueError, OverflowError):
        # OverflowError: a huge JSON integer (10**400) cannot become a float;
        # it is invalid input, not a crash.
        return 0.0


def fill_missing_from_base(
    cfg: "ProjectConfig",
    assembled: dict,
    project_dir: str,
    *,
    root_fd: int | None = None,
) -> None:
    """Fill a hybrid config's missing fields; explicit ecc.toml values win.

    Presence, not truthiness: a key present in ecc.toml — even with an
    empty value — stays explicit and faces validation instead of being
    silently replaced by the manifest layer.
    """
    explicit = cfg._explicit_keys
    sdc_resolved = (
        "design.sdc" in explicit
        and bool(cfg.config_path)
        and bool(cfg.design_sdc)
        and cfg._timing_input_error is None
    )
    if "design.name" not in explicit:
        cfg.design_name = assembled["design_name"]
    if "design.top" not in explicit:
        cfg.design_top = assembled["top_module"]
    if "design.clock_port" not in explicit and not sdc_resolved:
        cfg.design_clock_port = assembled["clock"]
        cfg._clock_material = assembled["clock"]
    if "design.rtl" not in explicit:
        cfg.design_rtl = _source_rtl(assembled)
    for dotted, field_name, source_key in (
        ("design.netlist", "design_netlist", "netlist"),
        ("design.golden_netlist", "design_golden_netlist", "golden_netlist"),
        ("design.def", "design_def", "origin_def"),
        ("design.sdc", "design_sdc", "sdc"),
        ("design.spef", "design_spef", "spef"),
    ):
        if dotted not in explicit:
            setattr(cfg, field_name, _source_path(assembled, source_key, project_dir))
    if "pdk.name" not in explicit:
        cfg.pdk_name = assembled["pdk"]
    if "pdk.root" not in explicit:
        cfg.pdk_root = assembled["pdk_root"]
    if "design.frequency_mhz" not in explicit and not sdc_resolved:
        cfg.design_frequency_mhz = _assembled_frequency(assembled)
    cfg.manifest_origin_def = _source_origin_def(assembled, project_dir)
    if "design.sdc" not in explicit or not cfg.config_path:
        from chipcompiler.project.inputs.timing import resolve_timing_input_metadata

        resolve_timing_input_metadata(cfg, root_fd=root_fd)


def layer_divergences(cfg, assembled: dict, entry) -> list[str]:
    """Keys where the ecc.toml layer overrides a different manifest value.

    Paths are normalized against the project root before comparison.
    Presence-keyed like the fill: only keys
    present in ecc.toml are compared — an explicit empty value diverges
    from a non-empty base; an absent key never diverges. *entry* (the
    selected manifest workspace, possibly None) supplies the lower-layer
    flow range.
    """
    explicit = cfg._explicit_keys
    keys: list[str] = []
    for dotted, field_name, key in (
        ("design.name", "design_name", "design_name"),
        ("design.top", "design_top", "top_module"),
        ("design.clock_port", "design_clock_port", "clock"),
        ("pdk.name", "pdk_name", "pdk"),
    ):
        base_value = assembled.get(key) or ""
        if dotted in explicit and str(base_value) != str(getattr(cfg, field_name, "")):
            keys.append(key)

    base_root = _normalize_path(cfg.project_dir, assembled.get("pdk_root"))
    toml_root = _normalize_path(cfg.project_dir, cfg.pdk_root)
    if "pdk.root" in explicit and base_root != toml_root:
        # An explicit empty root takes effect through the env fallback (the
        # same resolution a run uses); only a genuinely different effective
        # root diverges from the manifest base.
        effective_root = toml_root or _env_resolved_pdk_root(cfg)
        if effective_root != base_root:
            keys.append("pdk_root")

    # Ordered comparison: source order is execution-significant (filelist
    # compilation order), so a reordered list diverges; duplicates survive.
    base_sources = _normalized_sources(cfg.project_dir, _source_rtl(assembled))
    toml_sources = _normalized_sources(cfg.project_dir, cfg.design_rtl)
    if "design.rtl" in explicit and base_sources != toml_sources:
        keys.append("rtl")

    from chipcompiler.params import lookup_schema, validate_schema_type

    # A [params.design] key supersedes the [design] frequency — the
    # standalone value is inert and must not warn on its own.
    manifest_frequency = assembled.get("frequency_mhz")
    if (
        "design.frequency_mhz" in explicit
        and "design.frequency_mhz" not in cfg.params_overrides
        and manifest_frequency is not None
    ):
        schema = lookup_schema("design.frequency_mhz")
        if schema is None:
            keys.append("frequency_max")
        else:
            coerced, type_err = validate_schema_type(manifest_frequency, schema)
            if type_err or coerced != cfg.design_frequency_mhz:
                keys.append("frequency_max")

    # An explicit valid preset overrides the entry's declared range (GUI
    # range vocabulary on both sides); an unknown preset is left to
    # validation instead of being projected here.
    if "flow.preset" in explicit and entry is not None:
        preset_range = PRESET_MANIFEST_RANGE.get(cfg.flow_preset)
        if preset_range is not None and preset_range != (entry.start_step, entry.end_step):
            keys.append("flow")

    return keys


def _normalize_path(project_dir: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    if os.path.isabs(value):
        return os.path.normpath(value)
    return os.path.normpath(os.path.join(project_dir, value))


def _env_resolved_pdk_root(cfg) -> str:
    """The env-fallback root an explicit empty ``pdk.root`` actually uses."""
    from chipcompiler.project.config import resolve_pdk_root

    return _normalize_path(cfg.project_dir, resolve_pdk_root(cfg))


def _normalized_sources(project_dir: str, sources: list[str]) -> tuple[str, ...]:
    """Normalized source paths in declaration order, blanks dropped."""
    return tuple(
        normalized for source in sources if (normalized := _normalize_path(project_dir, source))
    )
