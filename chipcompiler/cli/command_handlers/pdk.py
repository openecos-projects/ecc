"""Handlers for the `ecc pdk` command group (PDK path configuration)."""

import os
from dataclasses import asdict
from pathlib import Path

from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project import effective_config
from chipcompiler.cli.project.toml_edit import set_pdk_root
from chipcompiler.project.records.manifest import CONFIG_FILENAME
from chipcompiler.utility.file import write_text_atomic


def _write_pdk_root(config_path: str, value: str) -> None:
    """Set `root = "<value>"` under the existing [pdk] table, preserving layout.

    The read-modify-write holds the project's exclusive lock, so a concurrent
    ``ecc.toml`` writer cannot be overwritten by this stale read.

    Raises OSError when the config cannot be read or replaced; handlers map
    that to a structured config_error at the command boundary.
    """
    from chipcompiler.project.manifest_write import manifest_lock

    with manifest_lock(Path(config_path).parent):
        original = Path(config_path).read_bytes().decode("utf-8")
        write_text_atomic(config_path, set_pdk_root(original, value))


def _write_root_or_error(config_path: str, value: str, project: str | None) -> CommandResult | None:
    """Persist the PDK root; maps I/O failures to a structured config_error."""
    from chipcompiler.cli.core.output import disclosure_cmd

    try:
        _write_pdk_root(config_path, value)
    except (OSError, ValueError) as exc:
        return CommandResult.err(
            [
                error_record(
                    "config_error",
                    path=config_path,
                    reason=str(exc),
                    inspect=disclosure_cmd("ecc check", project),
                )
            ]
        )
    return None


def _write_project_root(ctx: CommandContext, config_path: str, value: str) -> CommandResult | None:
    """Set or clear `[pdk] root`; an empty *value* clears it.

    In a manifest project this is the edit `ecc project set/unset pdk.root`
    makes, so `project.json` follows `ecc.toml` and the two never diverge.
    """
    if ctx.project_state != "manifest":
        return _write_root_or_error(config_path, value, ctx.project)
    from chipcompiler.cli.command_handlers.project_config import apply_manifest_change

    if value:
        return apply_manifest_change(ctx, sets=(f"pdk.root={value}",))
    return apply_manifest_change(ctx, unsets=("pdk.root",))


def _resolve_root_source(cfg, project_dir: str) -> tuple[str, str]:
    """Return (resolved_root, source) where source names the winning resolver."""
    if cfg is not None and cfg.pdk_root:
        from chipcompiler.cli.project.config import _resolve_path

        return _resolve_path(cfg.project_dir or project_dir, cfg.pdk_root), "ecc.toml"
    from chipcompiler.cli.project.config import resolve_env_pdk_root

    root, env_var = resolve_env_pdk_root(require_dir=True)
    if root:
        return root, env_var
    return "", "unbound"


def _contents_record(
    cfg, root: str, name: str, profile: str | None = None, *, flow_config=None
) -> dict:
    from chipcompiler.cli.project.config import resolve_pdk_overrides
    from chipcompiler.cli.project.run_preflight import pdk_problem_for_project
    from chipcompiler.data.pdk import get_pdk
    from chipcompiler.data.pdk.profiles import SCHEMA, inspect_profile
    from chipcompiler.utility import JsonReadError

    overrides = resolve_pdk_overrides(cfg) if cfg else {}
    report = None
    views = None
    missing = []
    try:
        views = get_pdk(name, root, overrides=overrides, validate=False)
        if profile and views.config_variant == SCHEMA:
            report = inspect_profile(
                views,
                profile,
                params=cfg.params_overrides if cfg else {},
                check_hashes=True,
                require_rcx=cfg is None,
            )
        missing = views.missing_files(overrides)
        problem = pdk_problem_for_project(cfg, flow_config, missing_files=missing) if cfg else None
        views.validate(overrides)
    except (JsonReadError, OSError, ValueError) as exc:
        problem = str(exc)

    if report and report.problem:
        problem = report.problem
    record = {
        "pdk": "contents",
        "status": "incomplete" if problem else "pass",
        "reason": problem.replace("\n", " ") if problem else None,
        "tech_lef_path": str(views.tech) if views and views.tech else None,
        "lef_paths": [str(path) for path in views.lefs] if views else [],
        "lib_paths": [str(path) for path in views.libs] if views else [],
        "gds_paths": [str(path) for path in views.gds] if views else [],
        "missing_files": list(dict.fromkeys(os.path.relpath(path, root) for path in missing)),
    }
    if report:
        missing = list(dict.fromkeys([*record["missing_files"], *report.missing_files]))
        record.update(asdict(report), missing_files=missing)
    if not os.path.isdir(root):
        record.update(
            status="missing", reason=f"{root} does not exist", set_root="ecc pdk set-root <path>"
        )
    return record


def set_root(command_input, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.config import find_config_path

    raw = command_input.path.strip()
    if not raw:
        return CommandResult.err(
            [error_record("invalid_pdk_path", path=raw, reason="path is empty")]
        )
    path = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(path):
        return CommandResult.err(
            [
                error_record(
                    "invalid_pdk_path",
                    path=path,
                    reason=("not a PDK directory"),
                )
            ]
        )

    config_path = find_config_path(ctx.project_dir)
    if config_path is None:
        return CommandResult.err(
            [
                error_record(
                    "missing_config",
                    path=os.path.join(ctx.project_dir, CONFIG_FILENAME),
                )
            ]
        )
    error = _write_project_root(ctx, config_path, path)
    if error is not None:
        return error

    records = [
        {
            "pdk": "set-root",
            "status": "set",
            "path": path,
            "config": os.path.relpath(config_path, os.path.dirname(config_path) or "."),
            "check": "ecc check",
        }
    ]
    # Content problems are advisory here: a freshly cloned PDK without
    # `make unzip` still passes set-root, with a pointer to the fix.
    from chipcompiler.cli.project.config import load_project_config

    cfg = load_project_config(config_path)
    if cfg is not None:
        flow_config = None
        if ctx.project_state == "manifest":
            resolved = effective_config.resolve_effective_config(ctx, ctx.run_id, cfg)
            if not isinstance(resolved, CommandResult):
                cfg, flow_config, _ = resolved
        contents = _contents_record(cfg, path, cfg.pdk_name, flow_config=flow_config)
        if contents["status"] != "pass":
            contents["hint"] = (
                "populate the PDK root (e.g. `make unzip`), or override the missing "
                "path(s) under [pdk.overrides] in ecc.toml"
            )
            records.append(contents)
    return CommandResult.ok(records)


def show(command_input, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.config import load_run_config

    if ctx.config_error and command_input.root is None:
        from chipcompiler.cli.core.output import disclosure_cmd

        return CommandResult.err(
            [
                error_record(
                    "config_error",
                    reason=ctx.config_error,
                    inspect=disclosure_cmd("ecc check", ctx.project),
                )
            ]
        )
    flow_config = None
    if command_input.root is not None:
        cfg = None
        root, source = str(Path(command_input.root).expanduser().resolve()), "--root"
    else:
        cfg = ctx.config if ctx.config is not None else load_run_config(ctx.project_dir)
        if ctx.project_state == "manifest":
            resolved = effective_config.resolve_effective_config(ctx, ctx.run_id, cfg)
            if isinstance(resolved, CommandResult):
                return resolved
            cfg, flow_config, _ = resolved
        root, source = _resolve_root_source(cfg, ctx.project_dir)
    if not root:
        return CommandResult.err(
            [
                error_record(
                    "pdk_root_unavailable",
                    reason=(
                        "no PDK root is configured; set [pdk] root in ecc.toml "
                        "or export ECC_PDK_ROOT"
                    ),
                    set_root="ecc pdk set-root <path>",
                )
            ]
        )

    from chipcompiler.cli.project.config import infer_pdk_name

    pdk_name = command_input.pdk or (infer_pdk_name(root) if cfg is None else cfg.pdk_name)
    if cfg is not None and pdk_name != cfg.pdk_name:
        cfg = None
        flow_config = None
    records: list[dict[str, object]] = [
        {
            "pdk": "show",
            "name": pdk_name,
            "root": root,
            "source": source,
            "doctor": "ecc doctor",
            "set_root": "ecc pdk set-root <path>",
        }
    ]
    records.append(
        _contents_record(cfg, root, pdk_name, command_input.profile, flow_config=flow_config)
    )
    return CommandResult.ok(records)


def verify(command_input, ctx: CommandContext) -> CommandResult:
    result = show(command_input, ctx)
    if result.exit_code != 0:
        return result
    records = list(result.records)
    contents = next((record for record in records if record.get("pdk") == "contents"), None)
    if contents is None:
        return CommandResult.err(
            [error_record("pdk_contents_unavailable", reason="resolved PDK root is unavailable")]
        )
    from chipcompiler.cli.project.run_preflight import macro_gds_warnings

    contents["pdk"] = "verify"
    if contents.get("status") != "pass":
        return CommandResult.err(records, exit_code=1)
    records.extend(macro_gds_warnings(contents["lef_paths"], contents["gds_paths"]))
    return CommandResult.ok(records)


def unset(command_input, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.config import find_config_path

    config_path = find_config_path(ctx.project_dir)
    if config_path is None:
        return CommandResult.err([error_record("missing_config")])
    error = _write_project_root(ctx, config_path, "")
    if error is not None:
        return error
    return CommandResult.ok(
        [
            {
                "pdk": "unset",
                "status": "unset",
                "source": "explicit PDK environment selection",
            }
        ]
    )
