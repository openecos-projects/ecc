"""CLI configuration entry points and placement validation binding."""

from chipcompiler.project.config import (
    _CANONICAL_LOAD_PROJECT_CONFIG,
    CONFIG_FILENAME,
    FILELIST_SUFFIXES,
    FREQUENCY_ERROR,
    FREQUENCY_TYPE_ERROR,
    PDK_ROOT_ENV_VARS,
    RTL_SUFFIXES,
    SUPPORTED_PDK_NAMES,
    ConfigUnreadableError,
    ProjectConfig,
    ProjectNoClockDecisionResolver,
    _max_parallel_steps_problem,
    _parse_config,
    _pdk_root_from_env,
    _resolve_path,
    _resolve_pdk_root,
    _unsupported_flow_run_problem,
    _validate_pdk_contents,
    declaration_errors,
    find_config_path,
    infer_pdk_name,
    load_project_config,
    load_project_config_in_dir,
    project_field_type_errors,
    reload_project_config_in_dir,
    resolve_env_pdk_root,
    resolve_max_parallel_steps,
    resolve_pdk_overrides,
    resolve_pdk_root,
    resolve_project_dir,
    resolve_rtl,
    to_parameters,
)
from chipcompiler.project.config.validation import validate_project_config as _validate
from chipcompiler.project.inputs.timing import resolve_timing_input_metadata

__all__ = [
    "load_run_config",
    "validate_project_config",
    "CONFIG_FILENAME",
    "ConfigUnreadableError",
    "FILELIST_SUFFIXES",
    "FREQUENCY_ERROR",
    "FREQUENCY_TYPE_ERROR",
    "PDK_ROOT_ENV_VARS",
    "ProjectConfig",
    "ProjectNoClockDecisionResolver",
    "RTL_SUFFIXES",
    "SUPPORTED_PDK_NAMES",
    "_CANONICAL_LOAD_PROJECT_CONFIG",
    "_max_parallel_steps_problem",
    "_parse_config",
    "_pdk_root_from_env",
    "_resolve_path",
    "_resolve_pdk_root",
    "_unsupported_flow_run_problem",
    "_validate_pdk_contents",
    "declaration_errors",
    "find_config_path",
    "infer_pdk_name",
    "load_project_config",
    "load_project_config_in_dir",
    "project_field_type_errors",
    "reload_project_config_in_dir",
    "resolve_env_pdk_root",
    "resolve_max_parallel_steps",
    "resolve_pdk_overrides",
    "resolve_pdk_root",
    "resolve_project_dir",
    "resolve_rtl",
    "resolve_timing_input_metadata",
    "to_parameters",
]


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


def validate_project_config(
    cfg: ProjectConfig,
    *,
    validate_timing_input: bool = True,
    validate_pdk_contents: bool = True,
    cli_overrides: dict[str, object] | None = None,
) -> list[str]:
    from chipcompiler.cli.project.params import project_placement_parameters

    return _validate(
        cfg,
        resolve_placement=project_placement_parameters,
        validate_timing_input=validate_timing_input,
        validate_pdk_contents=validate_pdk_contents,
        cli_overrides=cli_overrides,
        validate_pdk=_validate_pdk_contents,
    )
