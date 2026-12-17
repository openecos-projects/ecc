import logging
import os
import tomllib
from dataclasses import dataclass, field
from math import isfinite
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from chipcompiler.rtl2gds import NoClockDecision

from chipcompiler.data.pdk import BUILTIN_PDK_NAMES
from chipcompiler.project.manifest import CONFIG_FILENAME
from chipcompiler.utility.filelist import FILELIST_SUFFIXES, RTL_SUFFIXES

from .config_fields import (
    FREQUENCY_ERROR,
    FREQUENCY_TYPE_ERROR,
    declaration_errors,
    project_field_type_errors,
)
from .timing_inputs import resolve_timing_input_metadata

#: PDK names `pdk.name` accepts: the built-in profiles of chipcompiler.data.pdk.
SUPPORTED_PDK_NAMES = BUILTIN_PDK_NAMES


def _unsupported_flow_run_problem(value: object) -> str:
    """Return the rejection reason for a present legacy ``[flow].run`` key."""
    return f"unsupported_flow_run: [flow].run is not supported ({value!r})"


# TODO: Move ecc.toml parsing and validation into chipcompiler.data.project_config
# as EccTomlConfig; then delete this module or keep only thin CLI glue here.
@dataclass
class ProjectConfig:
    design_name: str = ""
    design_top: str = ""
    design_rtl: list[str] = field(default_factory=list)
    design_netlist: str = ""
    design_golden_netlist: str = ""
    design_def: str = ""
    design_sdc: str = ""
    design_spef: str = ""
    design_clock_port: str = ""
    design_frequency_mhz: float = 0.0

    pdk_name: str = ""
    pdk_root: str = ""
    pdk_overrides: dict[str, object] = field(default_factory=dict)

    flow_preset: str = ""
    # Declared [flow] skip_steps spelling; None when the key is absent (the
    # code default then applies). An explicit declaration wins over the
    # manifest's per-workspace value, like every other key.
    flow_skip_steps: list[str] | None = None
    # Raw declared [flow] no_clock value. Presence in _explicit_keys
    # distinguishes explicit false from an absent flag; the canonical resolver
    # rejects non-Boolean declarations instead of coercing them.
    flow_no_clock: object = False
    # Raw declared [flow] klayout_signoff value; presence in _explicit_keys
    # distinguishes an explicit false from the absent (off) flag.
    flow_klayout_signoff: object = False
    # Declared [flow] lec_engine spelling; None when the key is absent (the
    # code default engine then applies).
    flow_lec_engine: str | None = None
    # Declared [flow] insert_steps spelling (``["lec@cts"]``); None when the
    # key is absent (nothing is inserted).
    flow_insert_steps: list[str] | None = None
    # Declared [flow] max_parallel_steps; None when the key is absent (the code
    # default then applies). A run-time knob only: it is never stored in the
    # workspace and does not take part in flow selection.
    flow_max_parallel_steps: int | None = None
    config_path: str = ""
    project_dir: str = ""

    params_overrides: dict[str, object] = field(default_factory=dict)

    # Manifest-backed layer (project.json projects): the manifest's origin DEF.
    manifest_origin_def: str = ""
    # True when this config was assembled from the manifest alone (no
    # ecc.toml): the workspace's own [flow] is then the run target source.
    manifest_driven: bool = False

    # Winning skip_steps layer recorded by effective-config resolution
    # ("project.json" / "ecc.toml"); None when never resolved.
    _skip_steps_source: str | None = field(default=None, init=False, repr=False)
    _toml_error: str | None = field(default=None, init=False, repr=False)
    _declaration_errors: list[str] = field(default_factory=list, init=False, repr=False)
    _field_type_errors: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _param_errors: list[str] = field(default_factory=list, init=False, repr=False)
    _timing_input_error: str | None = field(default=None, init=False, repr=False)
    # Raw design.clock_port material. The display/parameter field remains a
    # string for legacy callers, while inference must reject a declared list,
    # number or table rather than silently turning it into an empty clock.
    # None means a programmatically assembled config: use design_clock_port.
    _clock_material: object = field(default=None, init=False, repr=False)
    _pdk_config_errors: list[str] = field(default_factory=list, init=False, repr=False)
    _flow_config_errors: list[str] = field(default_factory=list, init=False, repr=False)
    # Parse provenance: dotted "<section>.<key>" names of every design/pdk/
    # flow key present in ecc.toml. An absent key may fill from a lower
    # (manifest) layer; an explicit value — even an empty/invalid one —
    # stays explicit and faces validation.
    _explicit_keys: frozenset = field(default_factory=frozenset, init=False, repr=False)


@dataclass(frozen=True)
class ProjectNoClockDecisionResolver:
    """Adapt project configuration to the canonical no-clock resolver."""

    config: ProjectConfig | None

    @property
    def declared(self) -> bool:
        return self.config is not None and "flow.no_clock" in self.config._explicit_keys

    def flow_config(self) -> dict[str, object]:
        if not self.declared:
            return {}
        assert self.config is not None
        return {"no_clock": self.config.flow_no_clock}

    def materials(self) -> dict[str, object] | None:
        if self.config is None:
            return None
        clock = getattr(self.config, "_clock_material", None)
        if clock is None:
            clock = getattr(self.config, "design_clock_port", None)
        return {"clock_port": clock}

    def resolve(self) -> "NoClockDecision":
        from chipcompiler.rtl2gds import resolve_no_clock

        return resolve_no_clock(self.flow_config(), materials=self.materials())


def load_project_config_in_dir(config_path: str, root_fd: int) -> ProjectConfig:
    """Parse *config_path* and its project-relative timing metadata from an open *root_fd*."""
    import io

    filename = os.path.basename(os.path.abspath(config_path))
    cfg_fd = os.open(filename, os.O_RDONLY, dir_fd=root_fd)
    with os.fdopen(cfg_fd, "rb") as handle:
        raw_bytes = handle.read()
    try:
        data = tomllib.load(io.BytesIO(raw_bytes))
    except tomllib.TOMLDecodeError as exc:
        cfg = ProjectConfig(config_path=config_path)
        cfg._toml_error = str(exc)
        return cfg
    return _parse_config(data, config_path, root_fd=root_fd)


def reload_project_config_in_dir(
    project_dir: str, cfg: ProjectConfig | None, root_fd: int
) -> ProjectConfig | None:
    """Reload ``<project_dir>/ecc.toml`` inside an already-guarded *root_fd*.

    Returns ``None`` when ``ecc.toml`` is absent, a freshly parsed config when
    ``cfg`` was ``None``, or ``cfg`` updated in place when ``cfg`` came from
    this project's ``ecc.toml``. Programmatic configs with another path pass
    through unchanged. Raises :class:`ConfigUnreadableError` on read failure.
    """
    expected = os.path.join(os.path.abspath(project_dir), CONFIG_FILENAME)
    if cfg is not None and (not cfg.config_path or os.path.abspath(cfg.config_path) != expected):
        return cfg
    try:
        fresh = load_project_config_in_dir(expected, root_fd)
    except FileNotFoundError as exc:
        try:
            os.lstat(CONFIG_FILENAME, dir_fd=root_fd)
        except FileNotFoundError:
            return None
        except OSError:
            pass
        raise ConfigUnreadableError(f"unreadable project config: {expected}: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigUnreadableError(f"unreadable project config: {expected}: {exc}") from exc
    if cfg is None:
        return fresh
    cfg.__dict__.clear()
    cfg.__dict__.update(fresh.__dict__)
    return cfg


def load_project_config(
    config_path: str, *, dir_fd: int | None = None, blocking: bool = True
) -> ProjectConfig:
    from chipcompiler.project.import_journal import run_project_read_consistent

    project_dir = os.path.dirname(os.path.abspath(config_path))
    return run_project_read_consistent(
        project_dir,
        lambda root_fd: load_project_config_in_dir(config_path, root_fd),
        dir_fd=dir_fd,
        blocking=blocking,
    )


_CANONICAL_LOAD_PROJECT_CONFIG = load_project_config


def _parse_config(data: dict, config_path: str, *, root_fd: int | None = None) -> ProjectConfig:
    design = data.get("design", {})
    pdk = data.get("pdk", {})
    flow = data.get("flow", {})

    if not isinstance(design, dict):
        design = {}
    if not isinstance(pdk, dict):
        pdk = {}
    if not isinstance(flow, dict):
        flow = {}

    project_dir = os.path.dirname(os.path.abspath(config_path))

    errors = declaration_errors(data)
    raw_frequency = design.get("frequency_mhz", 0)
    if isinstance(raw_frequency, bool) or not isinstance(raw_frequency, (int, float)):
        raw_frequency = 0
    rtl_raw = design.get("rtl", [])
    if not isinstance(rtl_raw, list) or not all(isinstance(path, str) for path in rtl_raw):
        rtl_raw = []

    def _str(val, default=""):
        return val if isinstance(val, str) else default

    pdk_overrides_raw = pdk.get("overrides", {})
    pdk_overrides = {} if not isinstance(pdk_overrides_raw, dict) else pdk_overrides_raw

    raw_run = flow.get("run")
    # Raw declared value (even an invalid one): presence is tracked through
    # _explicit_keys, and validate_project_config surfaces invalid shapes
    # instead of silently dropping them.
    skip_steps = flow.get("skip_steps")
    no_clock = flow.get("no_clock", False)
    klayout_signoff = flow.get("klayout_signoff", False)
    lec_engine = flow.get("lec_engine")
    insert_steps = flow.get("insert_steps")
    max_parallel_steps = flow.get("max_parallel_steps")

    cfg = ProjectConfig(
        design_name=_str(design.get("name", "")),
        design_top=_str(design.get("top", "")),
        design_rtl=rtl_raw,
        design_netlist=_str(design.get("netlist", "")),
        design_golden_netlist=_str(design.get("golden_netlist", "")),
        design_def=_str(design.get("def", "")),
        design_sdc=_str(design.get("sdc", "")),
        design_spef=_str(design.get("spef", "")),
        design_clock_port=_str(design.get("clock_port", "")),
        design_frequency_mhz=float(raw_frequency),
        pdk_name=_str(pdk.get("name", "")),
        pdk_root=_str(pdk.get("root", "")),
        pdk_overrides=pdk_overrides,
        flow_preset=_str(flow.get("preset", "")),
        flow_skip_steps=skip_steps,
        flow_no_clock=no_clock,
        flow_klayout_signoff=klayout_signoff,
        flow_lec_engine=lec_engine,
        flow_insert_steps=insert_steps,
        flow_max_parallel_steps=max_parallel_steps,
        config_path=config_path,
        project_dir=project_dir,
    )
    cfg._declaration_errors = errors
    cfg._clock_material = design.get("clock_port", "")
    cfg._field_type_errors = project_field_type_errors(data)

    if "run" in flow:
        cfg._flow_config_errors.append(_unsupported_flow_run_problem(raw_run))
    cfg._explicit_keys = frozenset(
        f"{section}.{key}"
        for section, table in (("design", design), ("pdk", pdk), ("flow", flow))
        for key in table
    )

    if not isinstance(pdk_overrides_raw, dict):
        cfg._pdk_config_errors = [
            "[pdk.overrides] must be a table (mapping), not " + type(pdk_overrides_raw).__name__
        ]

    params_raw = data.get("params")
    if isinstance(params_raw, dict):
        from chipcompiler.params import parse_toml_params

        flat, param_errors = parse_toml_params(params_raw, cfg.pdk_name or None)
        cfg.params_overrides = flat
        if param_errors:
            cfg._param_errors = param_errors

    resolve_timing_input_metadata(cfg, root_fd=root_fd)
    return cfg


def resolve_project_dir(project: str | None) -> str:
    if project:
        return os.path.abspath(project)
    return os.getcwd()


def find_config_path(project_dir: str) -> str | None:
    """The project config path when the entry lexically exists.

    Lexical presence, not readability: a symlink loop, a directory, or an
    otherwise stat-failing entry still counts as PRESENT so the read that
    follows fails loud (ConfigUnreadableError) instead of silently
    demoting the project to a lower-precedence configuration layer.
    """
    path = os.path.join(project_dir, CONFIG_FILENAME)
    return path if os.path.lexists(path) else None


class ConfigUnreadableError(ValueError):
    """The project's ecc.toml exists but cannot be read (I/O or encoding)."""


def load_run_config(project_dir: str, *, blocking: bool = True) -> ProjectConfig | None:
    """Parse the project's ecc.toml.

    None only when the file is absent. An existing but unreadable file
    raises :class:`ConfigUnreadableError` — callers must never silently
    fall back to defaults while a higher-precedence configuration is
    being ignored.
    """
    config_path = find_config_path(project_dir)
    if config_path is None:
        return None
    try:
        return (
            load_project_config(config_path)
            if blocking
            else load_project_config(config_path, blocking=False)
        )
    except BlockingIOError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigUnreadableError(f"unreadable project config: {config_path}: {exc}") from exc


def _supported_flow_presets() -> set[str]:
    from chipcompiler import rtl2gds as rtl2gds_api

    return set(rtl2gds_api.get_flow_builders())


def validate_project_config(
    cfg: ProjectConfig,
    *,
    validate_timing_input: bool = True,
    validate_pdk_contents: bool = True,
    cli_overrides: dict[str, object] | None = None,
) -> list[str]:
    if cfg._toml_error:
        return [f"malformed ecc.toml: {cfg._toml_error}"]

    project_timing_fields = {"design.sdc", "design.clock_port", "design.frequency_mhz"}
    errors = [
        *cfg._declaration_errors,
        *(
            problem
            for key, problem in cfg._field_type_errors.items()
            if validate_timing_input or key not in project_timing_fields
        ),
    ]

    for pe in cfg._pdk_config_errors:
        errors.append(f"invalid PDK configuration: {pe}")

    for pe in cfg._param_errors:
        errors.append(f"invalid params: {pe}")

    if validate_timing_input and (cfg.params_overrides or cli_overrides):
        from chipcompiler.cli.project.params import (
            placement_overrides,
            project_placement_parameters,
        )

        overrides = (cfg.params_overrides or {}) | (cli_overrides or {})
        if placement_overrides(overrides):
            try:
                project_placement_parameters(cfg, overrides)
            except (OSError, ValueError) as exc:
                errors.append(f"invalid params: placement: {exc}")

    if not cfg.design_name:
        errors.append("design.name is required")
    if not cfg.design_top:
        errors.append("design.top is required")

    try:
        no_clock = ProjectNoClockDecisionResolver(cfg).resolve()
    except ValueError as exc:
        no_clock = None
        errors.append(str(exc))

    if validate_timing_input:
        if cfg._timing_input_error:
            # Grouped timing-input semantics stay unchanged: a configured
            # file must still contain a valid uncommented primary clock.
            errors.append(cfg._timing_input_error)
        else:
            clock_retained = isinstance(cfg.design_clock_port, str) and bool(
                cfg.design_clock_port.strip()
            )
            requires_timing = clock_retained or no_clock is None or not no_clock.enabled
            if requires_timing and not clock_retained:
                errors.append("design.clock_port is required")
            if (
                requires_timing
                and FREQUENCY_TYPE_ERROR not in errors
                and FREQUENCY_ERROR not in errors
                and (not isfinite(cfg.design_frequency_mhz) or cfg.design_frequency_mhz <= 0)
            ):
                errors.append(FREQUENCY_ERROR)
    if not cfg.pdk_name:
        errors.append("pdk.name is required")
    elif cfg.pdk_name not in SUPPORTED_PDK_NAMES:
        errors.append(f"unsupported pdk.name: {cfg.pdk_name}")

    pdk_root = _resolve_pdk_root(cfg)
    if pdk_root:
        if not os.path.isdir(pdk_root):
            errors.append(f"pdk.root is not a directory: {cfg.pdk_root or '$(env)'}")
        elif validate_pdk_contents:
            pdk_err = _validate_pdk_contents(cfg.pdk_name, pdk_root, resolve_pdk_overrides(cfg))
            if pdk_err:
                errors.append(pdk_err)
    else:
        errors.append("pdk.root is required")

    if not cfg.flow_preset:
        errors.append("flow.preset is required")
    elif cfg.flow_preset not in _supported_flow_presets():
        errors.append(f"unsupported flow.preset: {cfg.flow_preset}")

    no_clock_enabled = no_clock is not None and no_clock.enabled
    if (
        cfg._explicit_keys & {"flow.skip_steps", "flow.no_clock", "flow.klayout_signoff"}
        or no_clock_enabled
    ):
        from chipcompiler.cli.project.flow_selection import effective_skip_steps

        try:
            effective_skip_steps(cfg, None)
        except ValueError as exc:
            if str(exc) not in errors:
                errors.append(str(exc))

    if "flow.insert_steps" in cfg._explicit_keys:
        from chipcompiler.rtl2gds import resolve_insert_steps

        try:
            resolve_insert_steps({"insert_steps": cfg.flow_insert_steps})
        except ValueError as exc:
            errors.append(str(exc))

    if (
        cfg._explicit_keys
        & {"flow.skip_steps", "flow.insert_steps", "flow.no_clock", "flow.klayout_signoff"}
        or no_clock_enabled
    ):
        from chipcompiler.cli.project.flow_selection import selection_errors

        errors.extend(error for error in selection_errors(cfg, None) if error not in errors)

    if "flow.lec_engine" in cfg._explicit_keys:
        from chipcompiler.rtl2gds import resolve_lec_engine

        try:
            resolve_lec_engine({"lec_engine": cfg.flow_lec_engine})
        except ValueError as exc:
            errors.append(str(exc))

    if "flow.max_parallel_steps" in cfg._explicit_keys:
        problem = _max_parallel_steps_problem(cfg.flow_max_parallel_steps)
        if problem:
            errors.append(problem)

    errors.extend(cfg._flow_config_errors)

    return errors


def _max_parallel_steps_problem(value: object) -> str | None:
    # bool is an int subclass: ``max_parallel_steps = true`` is not a count.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return f"flow.max_parallel_steps must be an integer >= 1, got {value!r}"
    return None


def resolve_max_parallel_steps(cfg: ProjectConfig | None) -> int:
    """The declared ``[flow] max_parallel_steps`` or the code default.

    *cfg* is None for a project without an ecc.toml (manifest-only). Raises
    ValueError for a declared value that is not an integer >= 1 (the message
    ``validate_project_config`` reports), so no caller renders, edits or runs
    with an unusable cap.
    """
    from chipcompiler.data import DEFAULT_MAX_PARALLEL_STEPS

    declared = None if cfg is None else cfg.flow_max_parallel_steps
    if declared is None:
        return DEFAULT_MAX_PARALLEL_STEPS
    problem = _max_parallel_steps_problem(declared)
    if problem:
        raise ValueError(problem)
    return declared


def to_parameters(cfg: ProjectConfig) -> dict:
    return {
        "pdk": cfg.pdk_name,
        "design": cfg.design_name,
        "top_module": cfg.design_top,
        "clock": cfg.design_clock_port.strip(),
        "frequency_max": cfg.design_frequency_mhz,
    }


def resolve_rtl(cfg: ProjectConfig) -> tuple[str, str, str]:
    if not cfg.design_rtl:
        return ("", "", "")

    rtl_path = _resolve_path(cfg.project_dir, cfg.design_rtl[0])
    suffix = os.path.splitext(rtl_path)[1].lower()

    if suffix in FILELIST_SUFFIXES:
        return ("filelist", "", rtl_path)
    if suffix in RTL_SUFFIXES:
        return ("rtl", rtl_path, "")

    if os.path.isfile(rtl_path):
        try:
            from chipcompiler.utility.filelist import parse_filelist, validate_filelist

            parse_filelist(rtl_path)
            _, missing = validate_filelist(rtl_path)
            if not missing:
                return ("filelist", "", rtl_path)
        except (OSError, ValueError) as e:
            logging.debug("File %s is not a valid filelist: %s", rtl_path, e)

    return ("rtl", rtl_path, "")


def _resolve_path(project_dir: str, path: str) -> str:
    path = os.path.expandvars(os.path.expanduser(path))
    if os.path.isabs(path):
        return path
    return os.path.join(project_dir, path)


def resolve_pdk_root(cfg: ProjectConfig) -> str:
    return _resolve_pdk_root(cfg)


def _resolve_pdk_root(cfg: ProjectConfig) -> str:
    if not cfg.pdk_root:
        return _pdk_root_from_env()
    return _resolve_path(cfg.project_dir, cfg.pdk_root)


def resolve_pdk_overrides(
    cfg: ProjectConfig,
    additional_overrides: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return pdk_overrides with path-field values resolved to absolute paths.

    PDK-content paths (PDK_CONTENT_PATH_FIELDS) resolve against the configured
    PDK root; design-data paths (sdc/spef) resolve against the project dir.
    Non-path values such as dont_use glob patterns pass through untouched.
    """
    from chipcompiler.data.pdk import PATH_LIST_FIELDS, PATH_SCALAR_FIELDS, PDK_CONTENT_PATH_FIELDS

    resolved = dict(cfg.pdk_overrides)
    if additional_overrides:
        resolved.update(additional_overrides)
    base_root = _resolve_pdk_root(cfg)
    for key, value in resolved.items():
        base = base_root if key in PDK_CONTENT_PATH_FIELDS else cfg.project_dir
        if key in PATH_SCALAR_FIELDS and isinstance(value, str):
            resolved[key] = _resolve_path(base, value) if value else ""
        elif key in PATH_LIST_FIELDS and isinstance(value, list):
            resolved[key] = [
                _resolve_path(base, element) if isinstance(element, str) else element
                for element in value
            ]
    return resolved


def infer_pdk_name(pdk_root: str) -> str:
    """Infer built-in PDK family for a root validated outside an ecc.toml project."""
    if pdk_root and os.path.isdir(os.path.join(pdk_root, "libs.ref", "sg13g2_stdcell")):
        return "sg13g2"
    return "ics55"


def _validate_pdk_contents(
    pdk_name: str, pdk_root: str, pdk_overrides: dict | None = None
) -> str | None:
    if not pdk_root:
        return None
    try:
        from chipcompiler.data.pdk import get_pdk

        get_pdk(pdk_name, pdk_root, overrides=pdk_overrides)
        return None
    except ValueError as exc:
        return str(exc)


PDK_ROOT_ENV_VARS = ("ECC_PDK_ROOT", "CHIPCOMPILER_ICS55_PDK_ROOT")


def resolve_env_pdk_root(*, require_dir: bool = True) -> tuple[str, str]:
    """Return ``(normalized_path, env_var)`` for the first configured PDK root env var."""
    for env_var in PDK_ROOT_ENV_VARS:
        raw = os.environ.get(env_var, "").strip()
        if not raw:
            continue
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))
        if not require_dir or os.path.isdir(path):
            return path, env_var
        return "", ""
    return "", ""


def _pdk_root_from_env() -> str:
    return resolve_env_pdk_root(require_dir=True)[0]
