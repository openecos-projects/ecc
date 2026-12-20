"""Handlers for project-level ``ecc.toml`` declarations."""

import json
import os
import tomllib
from pathlib import Path

from chipcompiler.cli.core.errors import CommandError, command_handler
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.project.timing_inputs import shadowed_clock_warnings
from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.project.config.fields import (
    lookup_project_field,
    parse_project_field_values,
    update_design_rtl_list,
)
from chipcompiler.cli.project.timing_inputs import shadowed_clock_warnings
from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
from chipcompiler.project.import_journal import read_project_file_consistent
from chipcompiler.project.manifest import CONFIG_FILENAME
from chipcompiler.project.manifest_write import manifest_lock
from chipcompiler.project.records.manifest import CONFIG_FILENAME
from chipcompiler.utility.file import write_text_atomic


@command_handler
def project_set(args, ctx: CommandContext) -> CommandResult:
    field = _require_field(args.key)
    try:
        value = parse_project_field_values(field, args.values)
    except ValueError as exc:
        return CommandResult.err(
            [error_record("invalid_project_value", key=args.key, reason=str(exc))]
        )
    config_path = _require_config_path(ctx)
    committed_cfg = None
    if ctx.project_state == "manifest":
        raw = json.dumps(value) if field.list_value else str(value)
        committed_cfg, error = _apply_manifest_change(ctx, sets=(f"{field.key}={raw}",))
    else:
        # A legacy project edits ecc.toml directly: the read-modify-write
        # holds the project lock so a concurrent writer's change survives.
        with manifest_lock(ctx.project_dir):
            if field.table == "pdk.overrides":
                pdk_error = _validate_pdk_override(config_path, field, value)
                if pdk_error is not None:
                    return pdk_error
            _set_value(config_path, field, value)
        error = None
    if error is not None:
        raise CommandError.from_result(error)
    return CommandResult.ok(
        [
            *shadowed_clock_warnings(config_path, (field.key,), cfg=committed_cfg),
            _record(field.key, value, "set"),
        ]
    )


def project_apply(args, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.project_application import (
        ProjectApplicationError,
        apply_project_with_config,
    )

    try:
        changed, committed_cfg = apply_project_with_config(
            ctx.project_dir,
            sets=args.sets,
            unsets=args.unsets,
            add_rtl=args.add_rtl,
            remove_rtl=args.remove_rtl,
            blocking=not args.no_wait,
        )
    except BlockingIOError:
        return CommandResult.err([error_record("project_busy")], exit_code=20)
    except ProjectApplicationError as exc:
        return CommandResult.err([error_record(exc.code, key=exc.key, reason=str(exc))])
    set_keys = tuple(item.partition("=")[0].strip() for item in args.sets or ())
    config_path = os.path.join(ctx.project_dir, CONFIG_FILENAME)
    return CommandResult.ok(
        [
            *shadowed_clock_warnings(config_path, set_keys, cfg=committed_cfg),
            {"project": "apply", "status": "applied", "changed": changed},
        ]
    )


def project_baseline(args, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.project_application import (
        ProjectApplicationError,
        select_qor_baseline,
    )
    from chipcompiler.project.records.manifest import ManifestError

    try:
        select_qor_baseline(ctx.project_dir, args.workspace_id, args.reason)
    except (ProjectApplicationError, ManifestError, OSError) as exc:
        return CommandResult.err([error_record("project_baseline_failed", reason=str(exc))])
    return CommandResult.ok(
        [{"project": "baseline", "status": "selected", "workspace": args.workspace_id}]
    )


def project_reconcile(args, ctx: CommandContext) -> CommandResult:
    from chipcompiler.cli.project.project_application import (
        ProjectApplicationError,
        reconcile_project_state,
    )
    from chipcompiler.project.records.manifest import ManifestError

    try:
        report = reconcile_project_state(ctx.project_dir, blocking=not args.no_wait)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except (ProjectApplicationError, ManifestError, OSError) as exc:
        return CommandResult.err([error_record("project_reconcile_failed", reason=str(exc))])
    record = {
        "project": "reconcile",
        "status": (
            "failed"
            if report.errors
            else "busy"
            if report.busy
            else "repaired"
            if report.repairs
            else "consistent"
        ),
        "repairs": list(report.repairs),
        "busy": list(report.busy),
        "errors": list(report.errors),
    }
    if report.errors:
        return CommandResult.err([record])
    if report.busy:
        return CommandResult.err([record], exit_code=20)
    return CommandResult.ok([record])


@command_handler
def project_unset(args, ctx: CommandContext) -> CommandResult:
    field = _require_field(args.key)
    config_path = _require_config_path(ctx)
    if ctx.project_state != "manifest":
        return _legacy_unset(ctx, config_path, field)
    try:
        original = Path(config_path).read_bytes().decode("utf-8")
        changed = remove_scoped_key(original, field.table, field.name)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return CommandResult.err([_io_error(config_path, exc)])
    if changed is None:
        error = apply_manifest_change(ctx, unsets=(field.key,))
        if error is not None:
            return error
        return CommandResult.ok([_record(field.key, None, "no_value")])
    error = apply_manifest_change(ctx, unsets=(field.key,))
    if error is not None:
        return error
    return CommandResult.ok([_record(field.key, None, "unset")])


def _legacy_unset(ctx: CommandContext, config_path: str, field) -> CommandResult:
    """Remove *field* from ecc.toml with the whole edit inside the project lock."""
    with manifest_lock(ctx.project_dir):
        try:
            original = Path(config_path).read_bytes().decode("utf-8")
            changed = remove_scoped_key(original, field.table, field.name)
            if changed is not None:
                write_text_atomic(config_path, changed)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return CommandResult.err([_io_error(config_path, exc)])
    if changed is None:
        return CommandResult.ok([_record(field.key, None, "no_value")])
    return CommandResult.ok([_record(field.key, None, "unset")])


@command_handler
def project_add(args, ctx: CommandContext) -> CommandResult:
    return _change_rtl(args, ctx, add=True)


@command_handler
def project_remove(args, ctx: CommandContext) -> CommandResult:
    return _change_rtl(args, ctx, add=False)


def _table_section(data: dict, table: str) -> dict:
    section: object = data
    for part in table.split("."):
        if not isinstance(section, dict):
            return {}
        section = section.get(part)
    return section if isinstance(section, dict) else {}


@command_handler
def project_show(args, ctx: CommandContext) -> CommandResult:
    config_path = _require_config_path(ctx)
    try:
        raw = read_project_file_consistent(ctx.project_dir, CONFIG_FILENAME)
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return CommandResult.err([_io_error(config_path, exc)])
    if args.key is not None:
        field = _require_field(args.key)
        value = _table_section(data, field.table).get(field.name)
        return CommandResult.ok(
            [_record(field.key, value, "set" if value is not None else "no_value")]
        )
    records = []
    for field in _all_fields():
        value = _table_section(data, field.table).get(field.name)
        if value is not None:
            records.append(_record(field.key, value, "set"))
    return CommandResult.ok(records or [{"project": "show", "status": "empty"}])


def _change_rtl(args, ctx: CommandContext, *, add: bool) -> CommandResult:
    if args.key != "design.rtl":
        return CommandResult.err(
            [
                error_record(
                    "unsupported_project_collection",
                    key=args.key,
                    reason="only design.rtl supports add/remove",
                )
            ]
        )
    field = lookup_project_field("design.rtl")
    assert field is not None
    try:
        values = parse_project_field_values(field, args.values)
    except ValueError as exc:
        return CommandResult.err(
            [error_record("invalid_project_value", key=field.key, reason=str(exc))]
        )
    if not isinstance(values, list):
        return CommandResult.err(
            [
                error_record(
                    "invalid_project_value", key=field.key, reason="design.rtl requires a list"
                )
            ]
        )
    config_path = _require_config_path(ctx)
    status = "added" if add else "removed"
    if ctx.project_state == "manifest":
        committed_cfg, error = _apply_manifest_change(
            ctx,
            add_rtl=tuple(values) if add else (),
            remove_rtl=() if add else tuple(values),
        )
        if error is not None:
            raise CommandError.from_result(error)
        assert committed_cfg is not None
        return CommandResult.ok([_record(field.key, list(committed_cfg.design_rtl), status)])

    # A legacy project edits ecc.toml directly: read, recompute, and write
    # inside the project lock so a concurrent writer's change survives.
    with manifest_lock(ctx.project_dir):
        try:
            with open(config_path, "rb") as file:
                data = tomllib.load(file)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            return CommandResult.err([_io_error(config_path, exc)])
        try:
            updated = update_design_rtl_list(
                data,
                add=values if add else (),
                remove=() if add else values,
            )
        except ValueError as exc:
            return CommandResult.err(
                [error_record("invalid_project_config", key="design.rtl", reason=str(exc))]
            )
        _set_value(config_path, field, updated)
    return CommandResult.ok([_record(field.key, updated, status)])


def _apply_manifest_change(
    ctx: CommandContext,
    *,
    sets: tuple[str, ...] = (),
    unsets: tuple[str, ...] = (),
    add_rtl: tuple[str, ...] = (),
    remove_rtl: tuple[str, ...] = (),
):
    from chipcompiler.cli.project.project_application import (
        ProjectApplicationError,
        apply_project_with_config,
    )
    from chipcompiler.project.records.manifest import ManifestError

    try:
        _changed, committed_cfg = apply_project_with_config(
            ctx.project_dir,
            sets=sets,
            unsets=unsets,
            add_rtl=add_rtl,
            remove_rtl=remove_rtl,
            validate=False,
        )
    except BlockingIOError:
        return None, CommandResult.err([error_record("project_busy")], exit_code=20)
    except (ManifestError, ProjectApplicationError) as exc:
        code = getattr(exc, "code", "manifest_invalid")
        fields = {"reason": str(exc)}
        key = getattr(exc, "key", None)
        if key:
            fields["key"] = key
        return None, CommandResult.err([error_record(code, **fields)])
    return committed_cfg, None


def apply_manifest_change(
    ctx: CommandContext,
    *,
    sets: tuple[str, ...] = (),
    unsets: tuple[str, ...] = (),
    add_rtl: tuple[str, ...] = (),
    remove_rtl: tuple[str, ...] = (),
) -> CommandResult | None:
    """Apply one project edit to ``ecc.toml`` and ``project.json`` atomically.

    Skip full project validation to preserve project-set behavior on partially
    configured projects; the field value was already validated above.
    """
    _committed_cfg, error = _apply_manifest_change(
        ctx,
        sets=sets,
        unsets=unsets,
        add_rtl=add_rtl,
        remove_rtl=remove_rtl,
    )
    return error


def _validate_pdk_override(config_path: str, field, value: object) -> CommandResult | None:
    from chipcompiler.cli.project.config import load_project_config
    from chipcompiler.cli.project.params import validate_pdk_target
    from chipcompiler.params import lookup_schema

    schema = lookup_schema(f"pdk.{field.name}")
    if schema is None:
        return None
    try:
        pdk_config = load_project_config(config_path)
    except (OSError, UnicodeDecodeError) as exc:
        return CommandResult.err([_io_error(config_path, exc)])
    problem = validate_pdk_target(schema, value, pdk_config)
    if problem is not None:
        return CommandResult.err(
            [error_record("invalid_project_value", key=field.key, reason=problem)]
        )
    return None


def _set_value(config_path: str, field, value: object) -> None:
    """Apply one field edit, raising CommandError when the edit fails."""
    try:
        original = Path(config_path).read_bytes().decode("utf-8")
        updated = set_scoped_key(original, field.table, field.name, value)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CommandError([_io_error(config_path, exc)]) from exc
    try:
        write_text_atomic(config_path, updated)
    except OSError as exc:
        raise CommandError([_io_error(config_path, exc)]) from exc


def _io_error(config_path: str, exc: Exception) -> dict:
    return error_record("config_error", path=config_path, reason=str(exc))


def _require_field(key: str):
    field = lookup_project_field(key)
    if field is None:
        raise CommandError([error_record("unknown_project_field", key=key)])
    return field


def _require_config_path(ctx: CommandContext) -> str:
    path = os.path.join(ctx.project_dir, CONFIG_FILENAME)
    if not os.path.isfile(path):
        raise CommandError([error_record("missing_config", path=path)])
    return path


def _record(key: str, value: object, status: str) -> dict:
    return {"project_field": key, "value": value, "status": status, "source": "ecc.toml"}


def _all_fields():
    from chipcompiler.project.config.fields import PROJECT_FIELDS

    return PROJECT_FIELDS
