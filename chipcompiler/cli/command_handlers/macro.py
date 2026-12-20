"""Handlers for the manual macro-placement commands."""

import math
import sys
import uuid
from pathlib import Path

from chipcompiler.cli.command_handlers.param import (
    _load_toml_overrides,
    _manifest_mode_error,
    _project_parameter_edit,
    _remove_param_from_toml,
    _write_param_to_toml,
)
from chipcompiler.cli.core.errors import CommandError, command_handler
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.data.workspace.macro_location import (
    MACRO_ORIENTATIONS,
    parse_macro_location_tcl,
)
from chipcompiler.params import (
    lookup_schema,
    set_workspace_param,
    workspace_param_value,
)

MACRO_PARAM = "macro.placements"
_MAX_STDIN_BYTES = 4 * 1024 * 1024


@command_handler
def macro_set(args, ctx: CommandContext) -> CommandResult:
    schema = lookup_schema(MACRO_PARAM)
    entry = _entry(args)

    if getattr(args, "workspace", None) is not None:
        return _workspace_set(args, ctx, schema, entry)
    with _project_parameter_edit(ctx, MACRO_PARAM) as locked:
        return _project_set(args, locked, schema, entry)


@command_handler
def macro_remove(args, ctx: CommandContext) -> CommandResult:
    schema = lookup_schema(MACRO_PARAM)

    if getattr(args, "workspace", None) is not None:
        return _workspace_remove(args, ctx, schema)
    with _project_parameter_edit(ctx, MACRO_PARAM) as locked:
        return _project_remove(args, locked, schema)


@command_handler
def macro_import(args, ctx: CommandContext) -> CommandResult:
    schema = lookup_schema(MACRO_PARAM)
    if args.commit_step_output and args.workspace is None:
        return CommandResult.err(
            [
                error_record(
                    "invalid_parameter_scope",
                    reason="--commit-step-output requires --workspace and --step output",
                )
            ]
        )

    try:
        text = _read_import_text(args.path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return CommandResult.err(
            [error_record("file_unreadable", param=MACRO_PARAM, reason=str(exc))],
            exit_code=1,
        )
    try:
        placements = parse_macro_location_tcl(text)
    except ValueError as exc:
        return CommandResult.err(
            [error_record("invalid_value", param=MACRO_PARAM, reason=str(exc))], exit_code=1
        )

    if getattr(args, "workspace", None) is not None:
        return _workspace_import(args, ctx, schema, placements)
    with _project_parameter_edit(ctx, MACRO_PARAM) as locked:
        return _project_import(args, locked, schema, placements)


@command_handler
def macro_show(args, ctx: CommandContext) -> CommandResult:
    schema = lookup_schema(MACRO_PARAM)

    if getattr(args, "workspace", None) is not None:
        from chipcompiler.cli.command_handlers.workspace_params import _query_workspace

        with _query_workspace(ctx) as workspace:
            return _show_workspace_macros(ctx, workspace, schema)

    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    placements = _project_placements(ctx)
    return CommandResult.ok(
        [
            {
                "param": MACRO_PARAM,
                "placements": placements,
                "source": "ecc.toml",
            }
        ]
    )


def _show_workspace_macros(ctx: CommandContext, workspace, schema) -> CommandResult:
    from chipcompiler.data.workspace.paths import workspace_config_paths

    placements = _workspace_placements(workspace, schema)
    file_path = workspace_config_paths(workspace.directory)["macro_location"]
    record = {
        "param": MACRO_PARAM,
        "placements": placements,
        "file": str(file_path),
        "source": "workspace",
        "workspace": ctx.run_id,
    }
    try:
        file_placements = _read_file_placements(file_path)
    except CommandError as error:
        record["file_error"] = error.records[0].get("reason", str(error))
    else:
        record["file_placements"] = file_placements
        record["diverged"] = not _same_placements(placements, file_placements)
    return CommandResult.ok([record])


# ---------------------------------------------------------------------------
# Workspace scope
# ---------------------------------------------------------------------------


def _workspace_set(args, ctx: CommandContext, schema, entry: dict) -> CommandResult:
    from chipcompiler.cli.command_handlers.workspace_params import _mutate

    written: dict = {}

    def resolve_placements(workspace):
        current = _workspace_placements(workspace, schema)
        placements = _upsert(current, entry)
        written["placements"] = placements
        return placements

    def mutation(workspace):
        return set_workspace_param(workspace, schema, written["placements"])

    result = _mutate(ctx, schema, mutation, None, "set", resolve_value=resolve_placements)
    _annotate(result, args.instance, written.get("placements"))
    return result


def _workspace_remove(args, ctx: CommandContext, schema) -> CommandResult:
    from chipcompiler.cli.command_handlers.workspace_params import _mutate

    written: dict = {}

    def resolve_remaining(workspace):
        current = _workspace_placements(workspace, schema)
        if not any(entry.get("instance") == args.instance for entry in current):
            written["absent"] = current
            return None
        remaining = [entry for entry in current if entry.get("instance") != args.instance]
        written["placements"] = remaining
        return remaining

    def mutation(workspace):
        return set_workspace_param(workspace, schema, written["placements"])

    result = _mutate(ctx, schema, mutation, None, "set", resolve_value=resolve_remaining)
    if "absent" in written:
        return CommandResult.ok(
            [
                {
                    "param": MACRO_PARAM,
                    "instance": args.instance,
                    "placements": written["absent"],
                    "status": "absent",
                    "source": "workspace",
                    "workspace": ctx.run_id,
                }
            ]
        )
    record = _annotate(result, args.instance, written.get("placements"))
    if record is not None:
        record["status"] = "removed"
    return result


def _validate_placements(value: object) -> list:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise CommandError(
            [
                error_record(
                    "invalid_value",
                    param=MACRO_PARAM,
                    reason="macro.placements must be a list of placement objects",
                )
            ],
            exit_code=1,
        )
    return value


def _workspace_placements(workspace, schema) -> list:
    return _validate_placements(workspace_param_value(workspace, schema))


def _workspace_import(args, ctx, schema, placements: list) -> CommandResult:
    snapshot_path = Path(ctx.run_dir) / "home" / "engineering-snapshot.json"
    if not snapshot_path.is_file():
        if args.commit_step_output:
            return CommandResult.err(
                [
                    error_record(
                        "step_output_not_published",
                        param=MACRO_PARAM,
                        reason="Workspace has no published macro_placement output",
                    )
                ]
            )
        from chipcompiler.cli.command_handlers.workspace_params import _mutate

        def mutation(workspace):
            return set_workspace_param(workspace, schema, placements)

        result = _mutate(ctx, schema, mutation, placements, "set")
        _annotate_import(result, args.path, placements)
        return result
    from chipcompiler.engine import apply_workspace_parameters
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
    from chipcompiler.utility.workspace_lock import workspace_lock

    if ctx.manifest_error or ctx.project_state != "manifest" or ctx.run_id is None:
        return CommandResult.err(
            [
                error_record(
                    "workspace_macro_requires_managed_workspace",
                    reason=ctx.manifest_error or "Workspace must be declared in project.json",
                )
            ]
        )
    try:
        with workspace_lock(Path(ctx.run_dir), blocking=not args.no_wait):
            current = read_engineering_snapshot_from_directory(ctx.run_dir)
            expected = args.expected_revision or current["workspaceRevision"]
            apply_workspace_parameters(
                ctx.run_dir,
                expected,
                {MACRO_PARAM: placements},
                (),
                step_id="macro_placement" if args.commit_step_output else None,
                commit_step_output=args.commit_step_output,
                command_id=args.command_id or str(uuid.uuid4()),
                revision_pinned=bool(args.expected_revision),
            )
            committed = read_engineering_snapshot_from_directory(ctx.run_dir)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err(
            [error_record(exc.code, param=MACRO_PARAM, reason=str(exc), **exc.details)],
            exit_code=21 if exc.code == "revision_conflict" else 1,
        )
    except Exception as exc:
        return CommandResult.err(
            [error_record("workspace_macro_import_failed", param=MACRO_PARAM, reason=str(exc))]
        )
    result = CommandResult.ok(
        [
            {
                "param": MACRO_PARAM,
                "source": "workspace",
                "workspace": ctx.run_id,
                "workspace_revision": committed["workspaceRevision"],
            }
        ]
    )
    _annotate_import(result, args.path, placements)
    return result


# ---------------------------------------------------------------------------
# Project scope
# ---------------------------------------------------------------------------


def _project_set(args, ctx: CommandContext, schema, entry: dict) -> CommandResult:
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    current = _project_placements(ctx)

    placements = _upsert(current, entry)
    config_path = ctx.config.config_path if ctx.config is not None else None
    if config_path is None:
        return CommandResult.err([error_record("missing_config")], exit_code=1)
    try:
        _write_param_to_toml(config_path, schema, placements)
    except (OSError, ValueError) as exc:
        return CommandResult.err(
            [error_record("config_error", param=MACRO_PARAM, reason=str(exc))], exit_code=1
        )

    return CommandResult.ok(
        [
            {
                "param": MACRO_PARAM,
                "instance": args.instance,
                "x": args.x,
                "y": args.y,
                "orientation": args.orientation,
                "placements": placements,
                "status": "set",
                "source": "ecc.toml",
            }
        ]
    )


def _project_remove(args, ctx: CommandContext, schema) -> CommandResult:
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    current = _project_placements(ctx)

    if not any(entry.get("instance") == args.instance for entry in current):
        return CommandResult.ok(
            [
                {
                    "param": MACRO_PARAM,
                    "instance": args.instance,
                    "placements": current,
                    "status": "absent",
                    "source": "ecc.toml",
                }
            ]
        )

    remaining = [entry for entry in current if entry.get("instance") != args.instance]
    config_path = ctx.config.config_path if ctx.config is not None else None
    if config_path is None:
        return CommandResult.err([error_record("missing_config")], exit_code=1)
    try:
        if remaining:
            _write_param_to_toml(config_path, schema, remaining)
        else:
            _remove_param_from_toml(config_path, schema)
    except (OSError, ValueError) as exc:
        return CommandResult.err(
            [error_record("config_error", param=MACRO_PARAM, reason=str(exc))], exit_code=1
        )

    return CommandResult.ok(
        [
            {
                "param": MACRO_PARAM,
                "instance": args.instance,
                "placements": remaining,
                "status": "removed",
                "source": "ecc.toml",
            }
        ]
    )


def _project_placements(ctx: CommandContext) -> list:
    overrides, param_errors = _load_toml_overrides(ctx.project_dir)
    if param_errors:
        raise CommandError([error_record("invalid_param_config", reason=e) for e in param_errors])
    return _validate_placements(overrides.get(MACRO_PARAM, []))


def _project_import(args, ctx, schema, placements: list) -> CommandResult:
    if args.expected_revision is not None or args.command_id or args.no_wait:
        return CommandResult.err(
            [
                error_record(
                    "workspace_option_requires_workspace",
                    reason="revision, command ID, and no-wait options require --workspace",
                )
            ]
        )
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    config_path = ctx.config.config_path if ctx.config is not None else None
    if config_path is None:
        return CommandResult.err([error_record("missing_config")], exit_code=1)
    try:
        if placements:
            _write_param_to_toml(config_path, schema, placements)
        else:
            _remove_param_from_toml(config_path, schema)
    except (OSError, ValueError) as exc:
        return CommandResult.err(
            [error_record("config_error", param=MACRO_PARAM, reason=str(exc))], exit_code=1
        )

    return CommandResult.ok(
        [
            {
                "param": MACRO_PARAM,
                "source_file": args.path,
                "placements": placements,
                "status": "imported",
                "source": "ecc.toml",
            }
        ]
    )


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _entry(args) -> dict:
    if not args.instance.strip():
        raise CommandError(
            [error_record("invalid_value", param=MACRO_PARAM, reason="instance name is empty")],
            exit_code=1,
        )
    if args.orientation not in MACRO_ORIENTATIONS:
        raise CommandError(
            [
                error_record(
                    "invalid_value",
                    param=MACRO_PARAM,
                    reason="orientation must be one of " + "/".join(sorted(MACRO_ORIENTATIONS)),
                )
            ],
            exit_code=1,
        )
    if not math.isfinite(args.x) or not math.isfinite(args.y):
        raise CommandError(
            [error_record("invalid_value", param=MACRO_PARAM, reason="coordinates must be finite")],
            exit_code=1,
        )
    return {
        "instance": args.instance,
        "x": args.x,
        "y": args.y,
        "orientation": args.orientation,
    }


def _upsert(placements: list, entry: dict) -> list:
    remaining = [item for item in placements if item.get("instance") != entry["instance"]]
    remaining.append(entry)
    return remaining


def _annotate(result: CommandResult, instance: str, placements) -> dict | None:
    """Describe the effective macro state on a workspace mutation result."""
    if not result.records or result.exit_code != 0 or placements is None:
        return None
    record = result.records[0]
    record["instance"] = instance
    record["placements"] = placements
    if record.get("status") != "no_override":
        record["status"] = "set"
    return record


def _annotate_import(result: CommandResult, path: str, placements: list) -> None:
    if not result.records or result.exit_code != 0:
        return
    record = result.records[0]
    record["source_file"] = path
    record["placements"] = placements
    if record.get("status") != "no_override":
        record["status"] = "imported"


def _read_file_placements(path) -> list:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise CommandError(
            [
                error_record(
                    "file_unreadable",
                    param=MACRO_PARAM,
                    reason=f"{Path(path).name} is missing or unreadable",
                )
            ]
        ) from exc
    try:
        return parse_macro_location_tcl(text)
    except ValueError as exc:
        raise CommandError(
            [error_record("invalid_value", param=MACRO_PARAM, reason=str(exc))]
        ) from exc


def _read_import_text(path: str) -> str:
    if path != "-":
        return Path(path).read_text(encoding="utf-8")
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    payload = stream.read(_MAX_STDIN_BYTES + 1)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if len(payload) > _MAX_STDIN_BYTES:
        raise ValueError("stdin exceeds the 4 MiB limit")
    return payload.decode("utf-8")


def _same_placements(left: list, right: list) -> bool:
    """Order-insensitive placement comparison; order never affects placement."""
    return sorted(left, key=_placement_sort_key) == sorted(right, key=_placement_sort_key)


def _placement_sort_key(entry: dict) -> tuple:
    return (
        str(entry.get("instance", "")),
        _coordinate_sort_key(entry.get("x")),
        _coordinate_sort_key(entry.get("y")),
        str(entry.get("orientation", "")),
    )


def _coordinate_sort_key(value) -> tuple:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return ("n", float(value))
    return ("s", str(value))
