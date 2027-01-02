import os
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from chipcompiler.cli.command_handlers.param_step_values import (
    config_target_str,
    maps_to_str,
    parameter_metadata,
    pdk_target_str,
    placement_record_resolver,
    plain_support_fields,
    project_context,
    project_list_records,
    record_at_step,
    support_fields,
)
from chipcompiler.cli.core.errors import CommandError, command_handler
from chipcompiler.cli.core.line_records import json_literal
from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record
from chipcompiler.cli.core.types import CommandContext, CommandResult, OutputMode
from chipcompiler.cli.project.config import find_config_path
from chipcompiler.cli.project.flow_selection import project_preset_step_names
from chipcompiler.cli.project.param_edit import set_parameter, unset_parameter
from chipcompiler.cli.project.params import (
    project_parameter_pdk,
    project_placement_parameters,
    unsupported_native_parameter,
    validate_pdk_target,
)
from chipcompiler.cli.project.timing_inputs import shadowed_clock_warnings
from chipcompiler.data.config_params.common import FLOW_STEP_NAMES, PDK_SCOPE
from chipcompiler.data.flow.controls import SNAPSHOT_ALIAS, canonical_key, normalize_geometry_layer
from chipcompiler.data.step_parameters import (
    parse_step_key,
    split_step_key,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.params import (
    display_key_for,
    knob_id_for,
    list_schemas,
    lookup_schema,
    parse_value,
    resolve_parameters,
    validate_value,
)
from chipcompiler.project.records.manifest import CONFIG_FILENAME
from chipcompiler.utility.file import write_text_atomic


def _project_pdk(ctx: CommandContext) -> str | None:
    """The configured PDK family, which selects PDK-specific defaults and choices."""
    return getattr(ctx.config, "pdk_name", "") or None


def _manifest_mode_error(ctx: CommandContext) -> CommandResult | None:
    """ecc param operates on ecc.toml; manifest projects have none (yet)."""
    if ctx.config is None and ctx.project_state == "manifest":
        return CommandResult.err(
            [
                error_record(
                    "param_requires_ecc_toml",
                    reason="ecc param requires ecc.toml; project.json projects not supported yet",
                    path=os.path.join(ctx.project_dir, CONFIG_FILENAME),
                )
            ]
        )
    return None


def _step_key_error(key: str, step: str | None, reason: str) -> CommandResult:
    code = "parameter_step_required" if step is None else "parameter_not_applicable"
    return CommandResult.err([error_record(code, param=key, reason=reason)], exit_code=1)


def _parameter_flow_error(schema, ctx: CommandContext) -> CommandResult | None:
    preset = getattr(ctx.config, "flow_preset", "")
    step_names = project_preset_step_names(ctx.config)
    if step_names is None:
        return None
    if schema.in_flow(set(step_names)):
        return None
    return CommandResult.err(
        [error_record("parameter_not_in_flow", param=schema.param, preset=preset)],
        exit_code=1,
    )


def param_list(args, ctx: CommandContext) -> CommandResult:
    if (
        bool(getattr(args, "all", False))
        and (
            ctx.output_mode == OutputMode.PLAIN
            or (ctx.output_mode == OutputMode.JSON and ctx.config is None)
        )
        and getattr(args, "workspace", None) is None
        and getattr(args, "step", None) is None
    ):
        return CommandResult.ok(
            _parameter_catalog_records(json_output=ctx.output_mode == OutputMode.JSON)
        )
    if getattr(args, "workspace", None) is not None:
        from chipcompiler.cli.command_handlers import workspace_params

        return workspace_params.param_list(args, ctx)
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    toml_overrides, param_errors = _load_toml_overrides(ctx.project_dir)
    if param_errors:
        return CommandResult.err(
            [error_record("invalid_param_config", reason=e) for e in param_errors]
        )
    pdk = _project_pdk(ctx)
    resolved, _ = resolve_parameters(
        toml_overrides=toml_overrides, pdk=project_parameter_pdk(ctx.config)
    )
    selected_step = str(getattr(args, "step", None) or "")
    show_all = bool(getattr(args, "all", False))
    flow_step_names = project_preset_step_names(ctx.config) or []
    flow_steps = set(flow_step_names)
    if selected_step:
        from chipcompiler.data.flow.selection import parse_inserted_step

        known_steps = FLOW_STEP_NAMES | {StepEnum.FLOORPLAN.value, PDK_SCOPE}
        is_known = (
            selected_step in known_steps
            or selected_step in flow_steps
            or parse_inserted_step(selected_step) is not None
        )
        if not is_known:
            return CommandResult.err(
                [error_record("unknown_step", step=selected_step)], exit_code=1
            )
    try:
        records = project_list_records(
            ctx,
            resolved,
            toml_overrides,
            pdk,
            selected_step,
            show_all=show_all,
        )
    except (OSError, ValueError) as exc:
        return CommandResult.err([error_record("invalid_param_config", reason=str(exc))])
    return CommandResult.ok(records)


def _parameter_catalog_records(*, json_output: bool = False) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    context = project_context(None, {})
    for schema in sorted(list_schemas(), key=lambda item: item.param):
        record: dict[str, object] = {
            "record": "parameter",
            "id": schema.param,
            "type": schema.type,
            "default_literal": json_literal(schema.default),
            "applies_to": schema.applies,
            "maps_to_literal": json_literal(schema.maps_to),
        }
        display_key = display_key_for(schema.param)
        knob_id = knob_id_for(schema.param)
        if display_key is not None:
            record["display_key"] = display_key
        if knob_id is not None:
            record["knob_id"] = knob_id
        if schema.range is not None:
            record["range_literal"] = json_literal(list(schema.range))
        if schema.choices is not None:
            record["choices_literal"] = json_literal(list(schema.choices))
        if schema.unit is not None:
            record["unit"] = schema.unit
        if schema.description:
            record["description"] = schema.description
        if json_output:
            record.update(parameter_metadata(schema, schema.default, None, context))
            record.update(param=schema.param, default=schema.default, source="default")
        else:
            record.update(plain_support_fields(schema, context, value=schema.default))
        records.append(record)
    return records


def param_show(args, ctx: CommandContext) -> CommandResult:
    if getattr(args, "workspace", None) is not None:
        from chipcompiler.cli.command_handlers import workspace_params

        return workspace_params.param_show(args, ctx)
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    key = args.key
    step, schema, key_error = parse_step_key(key)
    if schema is None:
        return CommandResult.err(
            [
                error_record(
                    "unknown_parameter",
                    param=key,
                )
            ],
            exit_code=1,
        )
    if key_error is not None:
        return _step_key_error(key, step, key_error)

    toml_overrides, param_errors = _load_toml_overrides(ctx.project_dir)
    if param_errors:
        return CommandResult.err(
            [error_record("invalid_param_config", reason=e) for e in param_errors]
        )
    resolved, _ = resolve_parameters(
        toml_overrides=toml_overrides, pdk=project_parameter_pdk(ctx.config)
    )
    by_key = {r.key: r for r in resolved}
    try:
        resolve = placement_record_resolver(ctx.config, toml_overrides)
        rp = resolve(record_at_step(by_key, by_key[schema.param], step), step)
    except (OSError, ValueError) as exc:
        return CommandResult.err([error_record("invalid_param_config", param=key, reason=str(exc))])

    record = {
        "param": key,
        "value": rp.value,
        "default": rp.default,
        "source": rp.source,
        "type": schema.type,
        "applies": schema.applies,
        "maps_to": maps_to_str(schema.maps_to),
        "description": schema.description,
        "inspect": disclosure_cmd(f"ecc param show {key}", ctx.project),
        "set": disclosure_cmd(f"ecc param set {key}", ctx.project),
        "run": disclosure_cmd(f"ecc run --set {key}=<value>", ctx.project),
    }
    if schema.config_target is not None:
        record["config_target"] = config_target_str(schema.config_target)
    if schema.pdk_target is not None:
        record["pdk_target"] = pdk_target_str(schema.pdk_target)
    if schema.range is not None:
        record["range"] = f"[{schema.range[0]}, {schema.range[1]}]"
    choices = schema.choices_for(_project_pdk(ctx))
    if choices is not None:
        record["choices"] = ", ".join(choices)
    if schema.unit is not None:
        record["unit"] = schema.unit
    if ctx.output_mode == OutputMode.JSON:
        record.update(support_fields(schema, project_context(ctx.config, toml_overrides), step))

    return CommandResult.ok([record])


@contextmanager
def _project_parameter_edit(ctx: CommandContext, key: str):
    """Keep the entire read-modify-write under the same lock as project apply."""
    from chipcompiler.cli.project.config import load_project_config
    from chipcompiler.project.manifest_write import manifest_lock

    path = find_config_path(ctx.project_dir)
    if path is None:
        yield replace(ctx, config=None)
        return
    try:
        with manifest_lock(ctx.project_dir):
            # The invocation's config may predate another writer's commit.
            yield replace(ctx, config=load_project_config(path))
    except (OSError, UnicodeDecodeError) as exc:
        raise CommandError([error_record("config_error", param=key, reason=str(exc))]) from exc


@command_handler
def param_set(args, ctx: CommandContext) -> CommandResult:
    schema = lookup_schema(split_step_key(args.key)[1])
    if unsupported_native_parameter(schema):
        return CommandResult.err([error_record("unsupported_native_parameter", param=args.key)])
    if getattr(args, "workspace", None) is not None:
        from chipcompiler.cli.command_handlers import workspace_params

        return workspace_params.param_set(args, ctx)
    with _project_parameter_edit(ctx, args.key) as locked:
        return _project_set(args, locked)


def _project_set(args, ctx: CommandContext) -> CommandResult:
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    key = args.key
    raw_value = args.value

    step, schema, key_error = parse_step_key(key)
    if schema is None:
        return CommandResult.err([error_record("unknown_parameter", param=key)])
    if key_error is not None:
        return _step_key_error(key, step, key_error)
    flow_error = _parameter_flow_error(schema, ctx)
    if flow_error is not None:
        return flow_error

    try:
        value = parse_value(raw_value, schema)
    except ValueError as exc:
        return CommandResult.err([error_record("invalid_value", param=key, reason=str(exc))])

    val_errors = validate_value(value, schema, _project_pdk(ctx))
    if val_errors:
        return CommandResult.err([error_record("invalid_value", param=key, reason=val_errors[0])])

    if step == StepEnum.PLACEMENT.value and ctx.config is not None:
        overrides = dict(ctx.config.params_overrides or {})
        overrides[key] = value
        try:
            project_placement_parameters(ctx.config, overrides)
        except (OSError, ValueError) as exc:
            return CommandResult.err([error_record("invalid_value", param=key, reason=str(exc))])

    if ctx.config is None:
        return CommandResult.err([error_record("missing_config")])
    config_path = ctx.config.config_path

    if schema.pdk_target is not None:
        problem = validate_pdk_target(schema, value, ctx.config)
        if problem is not None:
            return CommandResult.err(
                [error_record("invalid_value", param=key, reason=problem)], exit_code=1
            )

    try:
        _write_param_to_toml(config_path, schema, value, step)
    except (OSError, ValueError) as exc:
        return CommandResult.err(
            [error_record("config_error", param=key, reason=str(exc))], exit_code=1
        )

    record = {
        "param": key,
        "value": value,
        "status": "set",
        "source": "ecc.toml",
        "applies_to": "next fresh/overwrite run",
    }
    registered = _registered_workspace_names(ctx.project_dir)
    if registered:
        record["registered_workspaces"] = ", ".join(registered)
    record["workspace_hint"] = (
        "existing workspaces ignore ecc.toml params; apply to one with: "
        + disclosure_cmd(
            f"ecc param set {key} <value> --workspace NAME",
            ctx.project,
        )
    )
    return CommandResult.ok([*shadowed_clock_warnings(config_path, (key,)), record])


@command_handler
def param_unset(args, ctx: CommandContext) -> CommandResult:
    if getattr(args, "workspace", None) is not None:
        from chipcompiler.cli.command_handlers import workspace_params

        return workspace_params.param_unset(args, ctx)
    with _project_parameter_edit(ctx, args.key) as locked:
        return _project_unset(args, locked)


def _project_unset(args, ctx: CommandContext) -> CommandResult:
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    key = args.key

    step, schema, key_error = parse_step_key(key)
    if schema is None:
        return CommandResult.err([error_record("unknown_parameter", param=key)])
    if key_error is not None:
        return _step_key_error(key, step, key_error)
    flow_error = _parameter_flow_error(schema, ctx)
    if flow_error is not None:
        return flow_error

    config_path = ctx.config.config_path if ctx.config is not None else None
    if config_path is None:
        return CommandResult.ok(
            [
                {
                    "param": key,
                    "status": "no_override",
                    "source": "default",
                }
            ]
        )

    try:
        removed = _remove_param_from_toml(config_path, schema, step)
    except (OSError, ValueError) as exc:
        return CommandResult.err(
            [error_record("config_error", param=key, reason=str(exc))], exit_code=1
        )

    if removed:
        toml_overrides, _ = _load_toml_overrides(ctx.project_dir)
        resolved, _ = resolve_parameters(
            toml_overrides=toml_overrides, pdk=project_parameter_pdk(ctx.config)
        )
        restored = next(
            item for item in resolved if item.param == schema.param and item.step is None
        )
        return CommandResult.ok(
            [
                {
                    "param": key,
                    "status": "unset",
                    "value": restored.value,
                    "source": "default",
                }
            ]
        )
    return CommandResult.ok(
        [
            {
                "param": key,
                "status": "no_override",
                "source": "default",
            }
        ]
    )


def param_diff(args, ctx: CommandContext) -> CommandResult:
    if getattr(args, "workspace", None) is not None:
        from chipcompiler.cli.command_handlers import workspace_params

        return workspace_params.param_diff(args, ctx)
    manifest_error = _manifest_mode_error(ctx)
    if manifest_error is not None:
        return manifest_error
    toml_overrides, param_errors = _load_toml_overrides(ctx.project_dir)
    if param_errors:
        return CommandResult.err(
            [error_record("invalid_param_config", reason=e) for e in param_errors]
        )
    resolved, _ = resolve_parameters(
        toml_overrides=toml_overrides, pdk=project_parameter_pdk(ctx.config)
    )

    records = []
    for rp in resolved:
        if rp.param != SNAPSHOT_ALIAS and rp.value != rp.default:
            records.append(
                {
                    "param": rp.key,
                    "value": rp.value,
                    "default": rp.default,
                    "source": rp.source,
                }
            )

    if not records:
        return CommandResult.ok([{"diff_status": "clean"}])

    return CommandResult.ok(records)


@command_handler
def param_apply(args, ctx: CommandContext) -> CommandResult:
    """Apply a parameter batch at Project or managed Workspace scope."""
    try:
        parsed_sets = _parse_parameter_sets(args.sets)
        _validate_parameter_patch(parsed_sets, args.unsets)
        values = normalize_geometry_layer(_parse_parameter_values(parsed_sets, ctx))
    except ValueError as exc:
        return CommandResult.err([error_record("invalid_parameter_patch", reason=str(exc))])
    if args.commit_step_output and args.step is None:
        return CommandResult.err(
            [
                error_record(
                    "invalid_parameter_scope",
                    reason="--commit-step-output requires --step and --workspace",
                )
            ]
        )
    if args.workspace is None:
        if args.step is not None or args.commit_step_output or args.expected_revision is not None:
            return CommandResult.err(
                [
                    error_record(
                        "invalid_parameter_scope",
                        reason="--step/--expected-revision require --workspace",
                    )
                ]
            )
        manifest_error = _manifest_mode_error(ctx)
        if manifest_error is not None:
            return manifest_error
        from chipcompiler.cli.project.project_application import (
            ProjectApplicationError,
            apply_project_with_config,
        )

        encoded_sets = tuple(f"{key}={raw}" for key, raw in parsed_sets)
        try:
            changed, committed_cfg = apply_project_with_config(
                ctx.project_dir,
                sets=encoded_sets,
                unsets=args.unsets,
                add_rtl=(),
                remove_rtl=(),
                blocking=not args.no_wait,
            )
        except BlockingIOError:
            return CommandResult.err([error_record("project_busy")], exit_code=20)
        except ProjectApplicationError as exc:
            return CommandResult.err([error_record(exc.code, param=exc.key, reason=str(exc))])
        config_path = os.path.join(ctx.project_dir, CONFIG_FILENAME)
        set_keys = tuple(key for key, _raw in parsed_sets)
        return CommandResult.ok(
            [
                *shadowed_clock_warnings(config_path, set_keys, cfg=committed_cfg),
                {
                    "status": "applied",
                    "scope": "project",
                    "changed": ", ".join(changed),
                },
            ]
        )

    if ctx.manifest_error or ctx.project_state != "manifest" or ctx.run_id is None:
        return CommandResult.err(
            [
                error_record(
                    "workspace_param_requires_managed_workspace",
                    reason=ctx.manifest_error
                    or "--workspace must select a workspace declared in project.json",
                )
            ]
        )
    from pathlib import Path

    from chipcompiler.engine import apply_workspace_parameters
    from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
    from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
    from chipcompiler.utility.workspace_lock import workspace_lock

    try:
        with workspace_lock(Path(ctx.run_dir), blocking=not args.no_wait):
            current = read_engineering_snapshot_from_directory(ctx.run_dir)
            expected = args.expected_revision or current["workspaceRevision"]
            updated = apply_workspace_parameters(
                ctx.run_dir,
                expected,
                values,
                args.unsets,
                step_id=args.step,
                commit_step_output=args.commit_step_output,
                command_id=args.command_id,
                revision_pinned=bool(args.expected_revision),
            )
            committed = read_engineering_snapshot_from_directory(ctx.run_dir)
    except BlockingIOError:
        return CommandResult.err([error_record("workspace_busy")], exit_code=20)
    except WorkspaceLifecycleError as exc:
        return CommandResult.err(
            [error_record(exc.code, reason=str(exc), **exc.details)],
            exit_code=21 if exc.code == "revision_conflict" else 1,
        )
    except Exception as exc:
        return CommandResult.err(
            [error_record("workspace_parameter_apply_failed", reason=str(exc))]
        )
    return CommandResult.ok(
        [
            {
                "status": "applied",
                "scope": "workspace",
                "workspace_id": ctx.run_id,
                "workspace": str(updated.directory),
                "workspace_revision": committed["workspaceRevision"],
            }
        ]
    )


def _parse_parameter_sets(values: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    parsed = []
    seen = set()
    for value in values:
        key, separator, raw = value.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ValueError(f"Invalid --set: {value}")
        if key in seen:
            raise ValueError(f"Duplicate --set: {key}")
        seen.add(key)
        parsed.append((key, raw))
    return tuple(parsed)


def _validate_parameter_patch(sets: tuple[tuple[str, str], ...], unsets: tuple[str, ...]) -> None:
    if not sets and not unsets:
        raise ValueError("At least one --set or --unset is required")
    unset_keys = {canonical_key(key) for key in unsets}
    if len(unset_keys) != len(unsets):
        raise ValueError("Duplicate --unset")
    overlap = {canonical_key(key) for key, _raw in sets} & unset_keys
    if overlap:
        raise ValueError(f"Parameter cannot be set and unset: {min(overlap)}")
    for key in (*[key for key, _raw in sets], *unsets):
        # Step-qualified keys (``placement:place.x``) are scoped by the apply target.
        if lookup_schema(split_step_key(key)[1]) is None:
            raise ValueError(f"Unknown parameter: {key}")


def _parse_parameter_values(
    sets: tuple[tuple[str, str], ...], ctx: CommandContext
) -> dict[str, object]:
    result = {}
    for key, raw in sets:
        schema = lookup_schema(split_step_key(key)[1])
        assert schema is not None
        if unsupported_native_parameter(schema):
            raise CommandError([error_record("unsupported_native_parameter", param=key)])
        flow_error = _parameter_flow_error(schema, ctx)
        if flow_error is not None and ctx.config is not None:
            raise ValueError(f"Parameter is not in the configured flow: {key}")
        try:
            value = parse_value(raw, schema)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
        errors = validate_value(value, schema, _project_pdk(ctx))
        if errors:
            raise ValueError(f"{key}: {errors[0]}")
        result[key] = value
    return result


def _registered_workspace_names(project_dir: str) -> list[str]:
    """Workspace ids registered in project.json ([] for non-manifest projects)."""
    from chipcompiler.project.records.manifest import ManifestError, load_manifest

    try:
        manifest = load_manifest(project_dir)
    except (ManifestError, OSError):
        return []
    return [workspace.workspace_id for workspace in manifest.workspaces]


def _load_toml_overrides(project_dir: str) -> tuple[dict[str, object], list[str]]:
    from chipcompiler.cli.project.config import load_project_config

    config_path = find_config_path(project_dir)
    if config_path is None:
        return {}, []

    try:
        cfg = load_project_config(config_path)
    except (OSError, UnicodeDecodeError) as exc:
        return {}, [f"unreadable ecc.toml: {exc}"]
    errors = list(getattr(cfg, "_param_errors", []))
    toml_error = getattr(cfg, "_toml_error", None)
    if toml_error:
        errors.insert(0, f"malformed ecc.toml: {toml_error}")
    overrides = dict(cfg.params_overrides)
    for pdk_key, value in cfg.pdk_overrides.items():
        schema = lookup_schema(f"pdk.{pdk_key}")
        if schema is not None and schema.pdk_target == pdk_key:
            overrides.setdefault(schema.param, value)
    if "design.frequency_mhz" not in overrides and cfg.design_frequency_mhz > 0:
        overrides["design.frequency_mhz"] = cfg.design_frequency_mhz
    return overrides, errors


# TODO: Move ecc.toml parameter editing into chipcompiler.data.project_config_edit
# or the future EccTomlConfig owner. CLI should only call the edit operation and
# translate its result into command records.
def _write_param_to_toml(config_path: str, schema, value: object, step: str | None = None) -> None:
    original = Path(config_path).read_bytes().decode("utf-8")
    new_text = set_parameter(original, schema, value, step)
    write_text_atomic(config_path, new_text)


def _remove_param_from_toml(config_path: str, schema, step: str | None = None) -> bool:
    original = Path(config_path).read_bytes().decode("utf-8")
    result = unset_parameter(original, schema, step)
    if result is None:
        return False

    write_text_atomic(config_path, result)
    return True
