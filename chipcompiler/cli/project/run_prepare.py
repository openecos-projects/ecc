#!/usr/bin/env python

"""Run preparation for manifest/virgin projects and fresh workspaces.

Pulled out of the command handler: run-target resolution for manifest and
virgin projects, manifest-backed config assembly, and fresh-run creation
and execution (the existing-run path lives in ``run_existing``). Imported
lazily by the run handler, so module-level imports here must stay cheap
(no chipcompiler.data at module level).
"""

import contextlib
import os
import sys
from pathlib import Path

from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.types import CommandResult, OutputMode
from chipcompiler.cli.inspection.failure import run_event_fields, run_failure_fields
from chipcompiler.cli.inspection.notices import run_notice_records

# A path component holds 255 bytes on the usual file systems; the lock and
# staging files created beside a workspace add a prefix and a suffix to its name.
MAX_WORKSPACE_NAME_BYTES = 200


def _workspace_name_too_long(workspace_name: str) -> bool:
    return len(os.fsencode(workspace_name)) > MAX_WORKSPACE_NAME_BYTES


def invalid_workspace_name(workspace_name: str) -> bool:
    return (
        not workspace_name
        or os.path.isabs(workspace_name)
        or "/" in workspace_name
        or (os.sep != "/" and os.sep in workspace_name)
        or workspace_name in (".", "..")
        or _workspace_name_too_long(workspace_name)
    )


def invalid_workspace_reason(workspace_name: str) -> str:
    """Why :func:`invalid_workspace_name` refuses *workspace_name*."""
    if workspace_name and _workspace_name_too_long(workspace_name):
        return (
            f"workspace name is {len(os.fsencode(workspace_name))} bytes long; "
            f"at most {MAX_WORKSPACE_NAME_BYTES} are allowed"
        )
    return "workspace must be a single path segment inside the project"


def invalid_workspace_selection(workspace_name: str) -> str:
    """The selection error (``kind: reason``) for a name the selector refuses."""
    if workspace_name and _workspace_name_too_long(workspace_name):
        return f"invalid_workspace: {invalid_workspace_reason(workspace_name)}"
    return f"invalid_workspace: {workspace_name!r} is not a single workspace name"


def _find_workspace_entry(manifest, workspace_name: str | None):
    """The declared workspace for a workspace name; auto-select one active entry."""
    if workspace_name is not None:
        return manifest.find_workspace(workspace_name)
    active = manifest.active_workspaces()
    return active[0] if len(active) == 1 else None


def resolve_manifest_run_target(command_input, ctx):
    """Resolve (run_dir, run_name, registered, warnings) for virgin/manifest projects.

    Returns a CommandResult error instead when the run cannot start:
    manifest_invalid, workspace_required, or invalid_workspace.
    """
    from chipcompiler.cli.core.records import error_record
    from chipcompiler.project.manifest import load_manifest

    project_dir = ctx.project_dir
    workspace_name = ctx.run_id
    explicit_path = ctx.run_dir if ctx.workspace_path_explicit else None

    if ctx.project_state == "virgin":
        run_name = workspace_name or "default"
        if invalid_workspace_name(run_name):
            return CommandResult.err(
                [
                    error_record(
                        "invalid_workspace",
                        workspace_id=run_name,
                        reason=invalid_workspace_reason(run_name),
                    )
                ]
            )
        return (explicit_path or os.path.join(project_dir, run_name), run_name, False, [])

    if ctx.manifest_error and ctx.manifest_error.startswith("manifest_invalid"):
        return CommandResult.err([error_record("manifest_invalid", reason=ctx.manifest_error)])

    manifest = load_manifest(project_dir)
    match = _find_workspace_entry(manifest, workspace_name)
    if match is None and workspace_name is None:
        active = manifest.active_workspaces()
        if active:
            ids = ", ".join(w.workspace_id for w in active)
            return CommandResult.err(
                [error_record("workspace_required", reason=f"declared workspaces: {ids}")]
            )
        return (os.path.join(project_dir, "default"), "default", False, [])

    if match is not None:
        if explicit_path is not None and os.path.realpath(match.workspace_path) != os.path.realpath(
            explicit_path
        ):
            return CommandResult.err(
                [
                    error_record(
                        "workspace_id_conflict",
                        workspace_id=workspace_name,
                        workspace=explicit_path,
                        reason=f"workspace is already declared at {match.workspace_path}",
                    )
                ]
            )
        return (match.workspace_path, match.workspace_id, True, [])

    if invalid_workspace_name(workspace_name):
        return CommandResult.err(
            [
                error_record(
                    "invalid_workspace",
                    workspace_id=workspace_name,
                    reason=invalid_workspace_reason(workspace_name),
                )
            ]
        )
    # An undeclared id that canonically lands on a DECLARED workspace's
    # path would operate that workspace under an alias the document never
    # spelled — bypassing its registration and runtime-process tracking
    # (live state comes from runtime_processes plus home/flow.json, not
    # from a workspaces[].status write-back). Refuse and name the declared
    # selector instead.
    candidate_path = explicit_path or os.path.join(project_dir, workspace_name)
    candidate_real = os.path.realpath(candidate_path)
    for workspace in manifest.workspaces:
        if os.path.realpath(workspace.workspace_path) == candidate_real:
            return CommandResult.err(
                [
                    error_record(
                        "workspace_not_declared",
                        workspace_id=workspace_name,
                        reason=f"workspace {workspace_name!r} is not declared in project.json; "
                        f"the workspace at that path is declared as {workspace.workspace_id!r}",
                    )
                ]
            )
    return (candidate_path, workspace_name, False, [])


def _workspace_failed_result(run_name: str, run_dir: str, reason: str | None) -> CommandResult:
    from chipcompiler.cli.core.records import error_record

    record = error_record("workspace_failed", workspace_id=run_name, workspace=run_dir)
    if reason is not None:
        record["reason"] = reason
    return CommandResult.err([record])


def _materialize_rtl_filelist(cfg) -> str:
    """Write the declared multi-entry rtl list as one generated filelist.

    Paths resolve against the project directory, mirroring resolve_rtl's
    single-source rule. Entries that are themselves filelists (``.f``) are
    expanded in place — a nested filelist copied verbatim would be fed to
    synthesis as an HDL source, silently dropping everything it names. The
    file is named ``filelist`` so the frozen origin copy is the same name
    ``load_workspace`` restores on reopen (a random temp basename would be
    lost, silently narrowing a resumed workspace to the first RTL source).
    Returns the filelist path.
    """
    import tempfile

    from chipcompiler.cli.project.config import FILELIST_SUFFIXES, _resolve_path
    from chipcompiler.utility.filelist import (
        parse_filelist,
        parse_incdir_directives,
    )
    from chipcompiler.utility.filelist import (
        resolve_path as resolve_filelist_entry,
    )

    temp_dir = tempfile.mkdtemp(prefix="ecc-rtl-")
    filelist_path = os.path.join(temp_dir, "filelist")
    with open(filelist_path, "w", encoding="utf-8") as f:
        for entry in cfg.design_rtl:
            resolved_entry = _resolve_path(cfg.project_dir, entry)
            if os.path.splitext(resolved_entry)[1].lower() in FILELIST_SUFFIXES:
                nested_dir = os.path.dirname(resolved_entry)
                for nested in parse_filelist(resolved_entry):
                    f.write(_quote_filelist_path(resolve_filelist_entry(nested, nested_dir)) + "\n")
                # Keep the nested file's include directives (rebased to
                # absolute): dropping them silently breaks `include sources.
                for incdir in parse_incdir_directives(resolved_entry):
                    f.write(f"+incdir+{resolve_filelist_entry(incdir, nested_dir)}\n")
            else:
                f.write(_quote_filelist_path(resolved_entry) + "\n")
    return filelist_path


def _quote_filelist_path(path: str) -> str:
    """Quote a filelist entry containing whitespace (Slang requires it)."""
    return f'"{path}"' if any(ch.isspace() for ch in path) else path


def create_command_spec(command_input, run_name: str) -> dict:
    """The request `workspace create` records under its command id."""
    return {
        "workspace": run_name,
        "from": command_input.from_step,
        "to": command_input.to_step,
        "parameters": list(command_input.param_set),
        **(
            {"stepSubprocess": step_subprocess}
            if (step_subprocess := getattr(command_input, "step_subprocess", None)) is not None
            else {}
        ),
    }


def _mark_explicit_frequency(resolved, parameters: dict) -> None:
    """Preserve explicit frequency overrides for legacy clock-list snapshots."""
    from chipcompiler.data.workspace.sdc_inputs import EXPLICIT_FREQUENCY_KEY

    sources = {item.param: item.source for item in resolved}
    explicit = sources.get("design.frequency_mhz", "default") != "default"
    if explicit:
        parameters[EXPLICIT_FREQUENCY_KEY] = True


def execute_fresh_run(
    command_input,
    ctx,
    cfg,
    run_dir: str,
    run_name: str,
    cli_overrides: dict,
    flow_config,
    project_state: str | None,
    warning_records: list[dict],
    *,
    workspace_registered: bool,
    owns_target: bool,
    backup_path: str | None = None,
    ws_locks=None,
    registration_created: bool = False,
    execute_flow: bool = True,
) -> CommandResult:
    """Create the workspace, seed it, execute the flow, and map the result.

    Fresh-run preparation and execution for a project run: parameter
    assembly, workspace creation, flow target seeding, virgin manifest
    generation, and engine execution. Live run state is never written back
    into workspaces[].status — it is derived from the runtime_processes
    registry plus home/flow.json. When *backup_path* is set the invocation
    overwrote an existing workspace by renaming it aside: a failure before
    the replacement is fully constructed restores the backup, and only a
    verified construction discards it. *ws_locks* is the caller's lock
    stack already holding the workspace lock (taken before the overwrite
    rename); when None this function takes the lock itself.
    """
    import shutil

    from chipcompiler import rtl2gds as rtl2gds_api
    from chipcompiler.cli.project.config import (
        ProjectNoClockDecisionResolver,
        resolve_max_parallel_steps,
        resolve_pdk_overrides,
        resolve_pdk_root,
        resolve_rtl,
        to_parameters,
    )
    from chipcompiler.cli.project.effective_config import flow_config_selects_steps
    from chipcompiler.data import create_workspace
    from chipcompiler.data.parameter import save_parameter, update_parameters
    from chipcompiler.data.workspace.config_overrides import CONFIG_OVERRIDES_KEY
    from chipcompiler.engine import EngineFlow

    project = ctx.project
    project_dir = ctx.project_dir
    write_back_repair = disclosure_cmd("ecc run", project, run_name)
    # Commit point: once the replacement is verified and the backup is
    # discarded, execution failures are a normal failed run — the new tree
    # stays, and cleanup must no longer touch it.
    committed_state = {"value": False}

    def commit_replacement() -> str | None:
        """Commit the verified replacement and dispose of the renamed-aside tree.

        Default: delete it. With ``keep_backup`` the replaced tree is kept as
        a sibling ``.<name>.replace-backup-<N>`` directory and registered as
        an archived manifest entry — best-effort bookkeeping that never fails
        the committed replacement. Either way, baseline/best pointers at the
        replaced generation follow the registered backup entry or clear when
        none was retained. Returns the retained backup path.
        """
        committed_state["value"] = True
        if backup_path is None:
            return None
        if not command_input.keep_backup:
            shutil.rmtree(backup_path, ignore_errors=True)
            if workspace_registered:
                _repoint_generation_pointers(
                    project_dir, run_name, None, warning_records, repair=write_back_repair
                )
            return None
        from chipcompiler.cli.core.records import error_record
        from chipcompiler.engine.workspace.backup import retain_replaced_tree
        from chipcompiler.project import register_workspace_backup

        retained = retain_replaced_tree(Path(backup_path), Path(run_dir))
        if retained is None:
            warning_records.append(
                error_record(
                    "workspace_backup_retain_failed",
                    workspace_id=run_name,
                    reason=f"backup rename failed; replaced workspace left at {backup_path}",
                )
            )
            if workspace_registered:
                _repoint_generation_pointers(
                    project_dir, run_name, None, warning_records, repair=write_back_repair
                )
            return None
        backup_workspace_id = None
        try:
            register_workspace_backup(project_dir, retained, source_workspace_id=run_name)
            backup_workspace_id = retained.name
        except (OSError, ValueError) as exc:
            warning_records.append(
                error_record(
                    "manifest_write_back_failed",
                    workspace_id=run_name,
                    reason=f"replace backup could not be registered in project.json: {exc}; "
                    "the backup directory remains on disk",
                    repair=write_back_repair,
                )
            )
        if workspace_registered:
            _repoint_generation_pointers(
                project_dir,
                run_name,
                backup_workspace_id,
                warning_records,
                repair=write_back_repair,
            )
        return str(retained)

    def cleanup_failed_target() -> list[str]:
        """Remove a partially created target and put a renamed-aside
        workspace back, so the previous artifacts survive the failure.
        Returns problems encountered while rolling back."""
        problems: list[str] = []
        if not owns_target or committed_state["value"]:
            return problems
        shutil.rmtree(run_dir, ignore_errors=True)
        if os.path.lexists(run_dir):
            problems.append(f"partial target could not be removed: {run_dir}")
        if backup_path is not None:
            try:
                os.replace(backup_path, run_dir)
            except OSError as exc:
                problems.append(f"previous workspace left at {backup_path}: {exc}")
        return problems

    def failed_workspace(reason: str | None) -> CommandResult:
        rollback_problems = cleanup_failed_target()
        if rollback_problems:
            reason = f"{reason}; rollback incomplete: {'; '.join(rollback_problems)}"
        if registration_created:
            from chipcompiler.project.manifest_write import remove_workspace_registration

            remove_workspace_registration(project_dir, run_name)
        return _workspace_failed_result(run_name, run_dir, reason)

    from chipcompiler.cli.project.design_inputs import resolve_design_inputs

    inputs = resolve_design_inputs(cfg)
    _, origin_verilog, input_filelist = resolve_rtl(cfg)
    origin_def = inputs.def_ or cfg.manifest_origin_def

    # The declared netlist is the synthesis OUTPUT consumed by a
    # post-synthesis entry step. A flow entering at Synthesis must use the
    # declared RTL, even when a netlist is also present in ecc.toml.
    from chipcompiler.cli.project.flow_selection import entry_step as fresh_entry_step

    entry_step = fresh_entry_step(cfg, flow_config)
    uses_netlist_input = bool(inputs.netlist) and entry_step != "synthesis"
    if uses_netlist_input:
        origin_verilog = inputs.netlist
        input_filelist = ""
    generated_filelist = None
    if len(cfg.design_rtl) > 1 and not uses_netlist_input:
        # Manifest-backed projects may declare several RTL sources;
        # materialize them as one generated filelist for creation. A failure
        # here must not strand a partial run target for the next run.
        try:
            generated_filelist = _materialize_rtl_filelist(cfg)
        except Exception as exc:
            return failed_workspace(str(exc))
        input_filelist = generated_filelist
        origin_verilog = ""
    parameters = to_parameters(cfg)
    if uses_netlist_input:
        # Preserve the creator's input role for Studio/CLI reopen symmetry.
        parameters["_input_mode"] = "postSynthesis"
    pdk_root = resolve_pdk_root(cfg)

    if cfg.params_overrides or cli_overrides:
        from chipcompiler.cli.project.params import project_parameter_pdk
        from chipcompiler.data.step_parameters import STEP_PARAMS_KEY
        from chipcompiler.params import (
            build_backend_overrides,
            build_config_overrides,
            build_pdk_overrides,
            build_step_params,
            resolve_parameters,
        )

        resolved, _ = resolve_parameters(
            toml_overrides=cfg.params_overrides,
            cli_overrides=cli_overrides,
            pdk=project_parameter_pdk(cfg),
        )
        update_parameters(build_backend_overrides(resolved), parameters)
        _mark_explicit_frequency(resolved, parameters)
        config_overrides = build_config_overrides(resolved)
        if config_overrides:
            update_parameters({CONFIG_OVERRIDES_KEY: config_overrides}, parameters)
        pdk_cli_overrides = build_pdk_overrides(resolved)
        param_sources = {item.key: item.source for item in resolved if item.is_explicit}
        step_params = build_step_params(resolved)
        if step_params:
            parameters[STEP_PARAMS_KEY] = step_params
    else:
        pdk_cli_overrides = {}
        param_sources = {}
    if "design.frequency_mhz" not in param_sources and cfg.design_frequency_mhz:
        # [design] frequency_mhz is not a [params] key; a value ecc.toml leaves
        # unset was filled from project.json.
        explicit = "design.frequency_mhz" in cfg._explicit_keys
        param_sources["design.frequency_mhz"] = "ecc.toml" if explicit else "project.json"
    if param_sources:
        from chipcompiler.params import PARAM_SOURCES_KEY

        parameters[PARAM_SOURCES_KEY] = param_sources

    from chipcompiler.utility.workspace_lock import workspace_lock

    # The workspace lock is taken BEFORE the target becomes discoverable
    # (flow.json appears in create_workspace), so a concurrent `ecc run` cannot
    # classify this target as existing and win the race to execute it. The lock
    # stays held through seeding and engine execution. The caller's stack
    # already holds it after an overwrite rename, so only a self-owned stack
    # enters it here.
    caller_locks = ws_locks is not None
    if ws_locks is None:
        ws_locks = contextlib.ExitStack()
    try:
        if not caller_locks:
            ws_locks.enter_context(
                workspace_lock(Path(run_dir), blocking=not command_input.no_wait)
            )
        try:
            workspace = create_workspace(
                directory=run_dir,
                origin_def=origin_def,
                origin_verilog=origin_verilog,
                pdk=cfg.pdk_name,
                parameters=parameters,
                input_filelist=input_filelist,
                pdk_root=pdk_root,
                pdk_overrides=resolve_pdk_overrides(cfg, pdk_cli_overrides),
                flow_config=flow_config,
                sdc=inputs.sdc,
                spef=inputs.spef,
                golden_verilog=inputs.golden_netlist,
            )
            if workspace is not None:
                workspace.__dict__["_ecc_project_dir"] = project_dir
        except Exception as exc:
            return failed_workspace(str(exc))
        finally:
            if generated_filelist is not None:
                with contextlib.suppress(OSError):
                    shutil.rmtree(os.path.dirname(generated_filelist))

        if workspace is None:
            return failed_workspace(None)

        # Seeding writes are part of the replacement construction: they run
        # before the commit point inside the recovery boundary, so a write
        # failure restores the renamed-aside previous workspace.
        try:
            if cli_overrides:
                import json

                provenance_path = os.path.join(run_dir, "home", "cli-param-overrides.json")
                os.makedirs(os.path.dirname(provenance_path), exist_ok=True)
                with open(provenance_path, "w") as _f:
                    json.dump(cli_overrides, _f)

            if not flow_config_selects_steps(flow_config):
                # CLI-born workspaces persist the named preset chain as
                # their target; a declared skip policy, LEC engine or inserted
                # steps ride along, normalized (validate_flow_config is the
                # normalizer).
                workspace_parameters = getattr(workspace, "parameters", None)
                if workspace_parameters is not None:
                    from chipcompiler.data.workspace.config import (
                        FLOW_POLICY_KEYS,
                        flow_section_from_flow_config,
                    )

                    policies = (
                        {key: flow_config[key] for key in FLOW_POLICY_KEYS if key in flow_config}
                        if isinstance(flow_config, dict)
                        else {}
                    )
                    workspace_parameters.data["_flow"] = flow_section_from_flow_config(
                        {"preset": cfg.flow_preset, **policies},
                        materials=ProjectNoClockDecisionResolver(cfg).materials(),
                    )
                    if not save_parameter(workspace_parameters):
                        return failed_workspace("failed to persist the flow target in params.toml")
        except Exception as exc:
            return failed_workspace(str(exc))

        # Engine execution still holds the workspace lock taken before
        # creation: a second `ecc run` taking the existing-workspace path
        # can never race this ledger or its outputs.
        try:
            engine_flow = EngineFlow(workspace=workspace)
            engine_flow.max_parallel_steps = resolve_max_parallel_steps(cfg)
            flow_builders = rtl2gds_api.get_flow_builders()
            if not engine_flow.has_init():
                # No-arg preset builders stay canonical; the configured LEC
                # engine, skip policy and inserted steps apply to their output
                # so every ledger-creation path filters through the same
                # resolvers.
                lec_engine = rtl2gds_api.resolve_lec_engine(flow_config)
                seeded = rtl2gds_api.substitute_lec_engine(
                    flow_builders[cfg.flow_preset](), lec_engine
                )
                for step, tool, state in rtl2gds_api.insert_flow_steps(
                    rtl2gds_api.filter_flow_steps(
                        seeded,
                        rtl2gds_api.resolve_skip_steps(
                            flow_config,
                            materials=ProjectNoClockDecisionResolver(cfg).materials(),
                        ),
                    ),
                    rtl2gds_api.resolve_insert_steps(flow_config),
                    lec_engine,
                ):
                    engine_flow.add_step(step=step, tool=tool, state=state)

            engine_flow.create_step_workspaces()

            # create_step_workspaces marks a failed dependency Incomplete and
            # stops: a ranged workspace can end up only partially constructed,
            # which is a failed run/refresh, never a success. The ledger read
            # tolerates stub flows so test doubles stay minimal.
            flow_ledger = getattr(getattr(engine_flow, "workspace", None), "flow", None)
            persisted_steps = flow_ledger.data.get("steps", []) if flow_ledger else []
            created_steps = getattr(engine_flow, "workspace_steps", None) or []
            if len(created_steps) < len(persisted_steps):
                missing = persisted_steps[len(created_steps)].get("name")
                return failed_workspace(f"step workspace creation failed at {missing}")

            # add_step saves the ledger without the options projection.
            # Write it once here, so the first workspace load finds a
            # complete flow.json and has nothing to rewrite.
            from chipcompiler.data.flow.options import (
                sync_flow_options_projection,
            )

            sync_flow_options_projection(workspace, persist=True)
            if command_input.step_subprocess is not None:
                from chipcompiler.data.workspace.execution import save_step_subprocess

                save_step_subprocess(workspace.flow, value=command_input.step_subprocess)

            # The replacement is fully constructed and verified: commit it.
            # The previous workspace's backup is obsolete (or retained as an
            # archived replace-backup under --keep-backup), the new tree owns
            # the target, and later failures are a normal failed run.
            from chipcompiler.engine.snapshot.store import create_engineering_snapshot

            if getattr(workspace, "directory", None):
                snapshot = create_engineering_snapshot(workspace, workspace_id=run_name)
                if command_input.command_id and not execute_flow:
                    from chipcompiler.engine.workspace.lifecycle import (
                        workspace_command_fingerprint,
                        write_workspace_command,
                    )
                    from chipcompiler.project.manifest import load_manifest

                    command_spec = create_command_spec(command_input, run_name)
                    write_workspace_command(
                        Path(run_dir),
                        command_input.command_id,
                        workspace_command_fingerprint(
                            "create" if backup_path is None else "refresh",
                            command_spec,
                            None,
                            command_input.expected_revision,
                        ),
                        snapshot["workspaceId"],
                        snapshot["workspaceRevision"],
                        metadata={
                            "operation": "create" if backup_path is None else "refresh",
                            "projectId": load_manifest(project_dir).project_id,
                            "workspaceId": run_name,
                            "workspacePath": str(Path(run_dir).resolve()),
                            "request": command_spec,
                            "expectedRevision": command_input.expected_revision,
                        },
                    )
            retained_backup = commit_replacement()

            if not workspace_registered:
                from chipcompiler.cli.project.config import resolve_pdk_root
                from chipcompiler.project.manifest_write import pre_register_workspace

                registration = pre_register_workspace(
                    project_dir,
                    cfg=cfg,
                    pdk_root=resolve_pdk_root(cfg),
                    workspace_id=run_name,
                    workspace_path=run_dir,
                    flow_config=flow_config,
                )
                if registration.startswith("conflict"):
                    return CommandResult.err(
                        [
                            {
                                "kind": "error",
                                "error": "workspace_conflict",
                                "workspace_id": run_name,
                                "workspace": run_dir,
                            }
                        ]
                    )
                if registration not in ("registered", "existing"):
                    return CommandResult.err(
                        [
                            {
                                "kind": "error",
                                "error": "workspace_registration_failed",
                                "workspace_id": run_name,
                                "workspace": run_dir,
                            }
                        ]
                    )
                workspace_registered = True

            if not execute_flow:
                return CommandResult.ok(
                    warning_records
                    + [
                        {
                            "workspace_id": run_name,
                            "status": "refreshed",
                            "workspace": run_dir,
                            "run": disclosure_cmd("ecc run", project, run_name),
                            **({"backup": retained_backup} if retained_backup else {}),
                        }
                    ]
                )

            from contextlib import nullcontext

            from chipcompiler.cli.rendering.progress import (
                preserve_cli_stdio,
                run_progress_event_sink,
                should_enable_run_progress,
            )
            from chipcompiler.engine import ExecutionPlan, execute

            if workspace_registered:
                from chipcompiler.cli.project.run_process import managed_run_process

                process_context = managed_run_process(
                    command_input,
                    project_dir,
                    run_name,
                    workspace,
                    workspace_path=run_dir,
                )
            else:
                process_context = nullcontext()
            with process_context as outcome:
                plan = ExecutionPlan(intent="run")
                if should_enable_run_progress(ctx, sys.stderr):
                    with (
                        preserve_cli_stdio(),
                        run_progress_event_sink(engine_flow, ctx, project, sys.stderr) as sink,
                    ):
                        execution = execute(engine_flow, plan, event_sink=sink)
                else:
                    execution = execute(engine_flow, plan)
                if outcome is not None:
                    outcome.record_execution(
                        succeeded=execution.succeeded,
                        failed_step_error=execution.failed_step_error,
                    )
            event_fields = run_event_fields(run_dir, outcome)
            notices = run_notice_records(
                engine_flow, (*execution.executed_steps, execution.failed_step)
            )

            if not execution.succeeded:
                failure_records = [
                    {
                        "workspace_id": run_name,
                        "status": "failed",
                        "workspace": run_dir,
                        "inspect_cmd": disclosure_cmd("ecc status", project, ctx.run_id),
                        "log": disclosure_cmd("ecc log", project, ctx.run_id),
                        **event_fields,
                        **run_failure_fields(
                            engine_flow.workspace.flow.data,
                            execution.failed_step,
                            project=project,
                            workspace=ctx.run_id,
                            json_output=ctx.output_mode is OutputMode.JSON,
                        ),
                    }
                ]
                return CommandResult.err(warning_records + failure_records + notices)
        except Exception as exc:
            from chipcompiler.project.runtime_processes import RuntimeProcessError

            if isinstance(exc, RuntimeProcessError):
                from chipcompiler.cli.project.run_process import runtime_process_error_result

                return runtime_process_error_result(exc, workspace_id=run_name, workspace=run_dir)
            from chipcompiler.cli.core.records import error_record

            rollback_problems = cleanup_failed_target()
            reason = str(exc)
            if rollback_problems:
                reason = f"{reason}; rollback incomplete: {'; '.join(rollback_problems)}"
            if registration_created:
                from chipcompiler.project.manifest_write import remove_workspace_registration

                remove_workspace_registration(project_dir, run_name)
            return CommandResult.err(
                warning_records
                + [
                    error_record(
                        "flow_failed",
                        workspace_id=run_name,
                        workspace=run_dir,
                        reason=reason,
                    )
                ]
            )
    finally:
        # A caller-owned stack outlives this function: the dispatcher closes
        # it after the engine run, so only a self-owned stack closes here.
        if not caller_locks:
            ws_locks.close()

    success_records = [
        {
            "workspace_id": run_name,
            "status": "success",
            "workspace": run_dir,
            "inspect_cmd": disclosure_cmd("ecc status", project, ctx.run_id),
            "log_cmd": disclosure_cmd("ecc log", project, ctx.run_id),
            **event_fields,
        }
    ]
    return CommandResult.ok(warning_records + success_records + notices)


def _repoint_generation_pointers(
    project_dir: str,
    run_name: str,
    backup_workspace_id: str | None,
    warning_records: list,
    *,
    repair: str,
) -> None:
    """Keep project generation pointers coherent after replacement."""
    from chipcompiler.cli.core.records import error_record
    from chipcompiler.project import repoint_generation_pointers

    try:
        repoint_generation_pointers(project_dir, run_name, backup_workspace_id)
    except (OSError, ValueError) as exc:
        warning_records.append(
            error_record(
                "manifest_write_back_failed",
                workspace_id=run_name,
                reason=f"baseline/best pointers could not be updated in project.json: {exc}",
                repair=repair,
            )
        )
