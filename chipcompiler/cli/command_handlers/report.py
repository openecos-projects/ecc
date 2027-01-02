"""Handlers for the `ecc report` command group (workspace-level reports)."""

import os
import shlex

from chipcompiler.cli.core.errors import CommandError, command_handler
from chipcompiler.cli.core.output import disclosure_cmd
from chipcompiler.cli.core.records import error_record, warning_record
from chipcompiler.cli.core.types import CommandContext, CommandResult
from chipcompiler.cli.inspection.discovery import (
    resolve_loaded_workspace,
    resolve_workspace_path,
    workspace_display,
)


def _safe_report_filename(name: str) -> str:
    """Reduce a design-derived filename to a safe basename.

    Design names reach the default report path, so path separators and
    dot-prefixed escapes must never survive into the destination.
    """
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)
    cleaned = cleaned.strip("._") or "design"
    return cleaned


def _write_report(report_name, default_filename, content, command_input, ctx, extra):
    """Write the report file (default: <workspace>/signoff/) and summarize."""
    from chipcompiler.utility.file import write_text_atomic

    workspace_display_dir = workspace_display(command_input, ctx)
    if command_input.output_path is not None:
        destination = os.path.abspath(os.path.expanduser(command_input.output_path))
    else:
        destination = os.path.join(
            workspace_display_dir, "signoff", _safe_report_filename(default_filename)
        )
    try:
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        # An existing report must survive a failed write, so the replacement
        # lands atomically instead of truncating in place.
        write_text_atomic(destination, content)
    except OSError as exc:
        return CommandResult.err(
            [
                error_record(
                    "report_write_failed",
                    path=destination,
                    reason=str(exc),
                )
            ]
        )
    record = {
        "report": report_name,
        "path": destination,
        "bytes": len(content.encode("utf-8")),
        "view": f"cat {shlex.quote(destination)}",
    }
    record.update(extra)
    record["status"] = "written"
    return CommandResult.ok([record])


def _resolve_compare_workspace_dir(compare_arg: str, ctx: CommandContext) -> str | None:
    expanded = os.path.expanduser(compare_arg)
    if os.path.isdir(expanded):
        return os.path.abspath(expanded)
    if ctx.project:
        from chipcompiler.project.records.manifest import load_manifest

        try:
            manifest = load_manifest(ctx.project)
        except Exception:
            manifest = None
        if manifest is not None:
            for ws_entry in getattr(manifest, "workspaces", ()):
                ws_id = getattr(ws_entry, "workspace_id", None)
                ws_name = getattr(ws_entry, "name", None)
                ws_path = getattr(ws_entry, "workspace_path", None)
                if compare_arg in (ws_id, ws_name) and ws_path and os.path.isdir(ws_path):
                    return ws_path
        direct = os.path.join(ctx.project, compare_arg)
        if os.path.isdir(direct):
            return os.path.abspath(direct)
    return None


def _load_compare_workspace(baseline_dir: str):
    import inspect

    from chipcompiler.storage.workspace import load_workspace

    load_kwargs = (
        {"read_only": True} if "read_only" in inspect.signature(load_workspace).parameters else {}
    )
    return load_workspace(baseline_dir, **load_kwargs)


def qor(command_input, ctx: CommandContext) -> CommandResult:
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    if failure is not None:
        return failure

    from chipcompiler.analysis.qor.report import build_qor_report

    try:
        report = build_qor_report(workspace)
    except Exception as exc:
        return CommandResult.err([error_record("report_failed", reason=str(exc))])

    delta_obj = None
    compare_arg = getattr(command_input, "compare", None)
    if compare_arg:
        baseline_dir = _resolve_compare_workspace_dir(compare_arg, ctx)
        if baseline_dir is None:
            return CommandResult.err(
                [
                    error_record(
                        "compare_workspace_missing",
                        baseline=compare_arg,
                        reason=f"baseline workspace not found: {compare_arg}",
                    )
                ]
            )
        try:
            from chipcompiler.analysis.qor.delta import compare_qor_analyses
            from chipcompiler.analysis.qor.loader import load_workspace_qor_inputs

            baseline_ws = _load_compare_workspace(baseline_dir)
            if baseline_ws is None:
                raise ValueError(f"failed to load baseline workspace: {baseline_dir}")
            baseline_report = build_qor_report(baseline_ws)
            try:
                cur_inputs = load_workspace_qor_inputs(workspace)
                base_inputs = load_workspace_qor_inputs(baseline_ws)
            except Exception:
                cur_inputs = base_inputs = None
            delta_obj = compare_qor_analyses(
                report,
                baseline_report,
                current_inputs=cur_inputs,
                baseline_inputs=base_inputs,
            )
        except Exception as exc:
            return CommandResult.err(
                [
                    error_record(
                        "compare_workspace_failed",
                        baseline=compare_arg,
                        reason=str(exc),
                    )
                ]
            )

    extra = {
        "design": report.design,
        "overall_score": report.overall_score,
        "qor_status": report.scalar_summary.status,
        "gate_status": report.feasibility.verdict,
        "closure_gap": report.feasibility.closure_gap,
        "dimensions": [
            {
                "dimension": dimension.key,
                "score": dimension.value,
                "state": dimension.state,
                "features": len(dimension.features),
            }
            for dimension in report.dimension_scores
        ],
        "inspect": disclosure_cmd("ecc signoff inspect", ctx.project, ctx.run_id),
    }
    if delta_obj is not None:
        extra["compare_verdict"] = delta_obj.verdict
        extra["baseline_gate_status"] = delta_obj.verdict_before
        extra["baseline_closure_gap"] = delta_obj.closure_gap_before
    if command_input.output.json:
        to_dict = getattr(report, "to_dict", None)
        if not callable(to_dict):
            return CommandResult.err(
                [error_record("report_failed", reason="QoR report has no JSON serializer")]
            )
        extra["qor"] = to_dict()
        if delta_obj is not None:
            extra["delta"] = delta_obj.to_dict()
        if command_input.output_path is None:
            return CommandResult.ok([{"report": "qor", "status": "ok", **extra}])

    from chipcompiler.analysis.qor.report import generate_qor_report

    try:
        content = generate_qor_report(workspace, report)
        if delta_obj is not None:
            from chipcompiler.analysis.qor.delta import render_qor_delta

            content += "\n\n" + render_qor_delta(delta_obj)
        if command_input.output_path and str(command_input.output_path).lower().endswith(
            (".md", ".markdown")
        ):
            from chipcompiler.analysis.qor.renderer import render_markdown

            content = render_markdown(report, content, delta_obj)
    except Exception as exc:
        return CommandResult.err([error_record("report_failed", reason=str(exc))])

    result = _write_report(
        "qor",
        f"{report.design or 'design'}_qor_report.txt",
        content,
        command_input,
        ctx,
        extra=extra,
    )
    if result.exit_code != 0:
        return result

    # Keep home/qor_report.json (what ECOS Studio reads) in step with the text
    # report, from the same snapshot, unless the caller redirected output with -o.
    if command_input.output_path is None:
        from chipcompiler.analysis.qor import write_qor_report

        try:
            write_qor_report(workspace, report)
        except OSError as exc:
            return CommandResult.ok(
                [*result.records, warning_record("qor_json_refresh_failed", reason=str(exc))]
            )
    return result


def checklist(command_input, ctx: CommandContext) -> CommandResult:
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    if failure is not None:
        return failure

    from chipcompiler.engine.signoff.report_checklist import (
        build_checklist_report,
        generate_checklist_report,
    )

    try:
        report = build_checklist_report(workspace)
        content = generate_checklist_report(workspace, report)
    except Exception as exc:
        return CommandResult.err([error_record("report_failed", reason=str(exc))])

    if not report.available:
        return CommandResult.err(
            [
                error_record(
                    "checklist_unavailable",
                    inspect=disclosure_cmd("ecc signoff inspect", ctx.project, ctx.run_id),
                )
            ]
        )

    return _write_report(
        "checklist",
        "checklist_report.txt",
        content,
        command_input,
        ctx,
        extra={
            "checklist_status": report.status,
            "items": len(report.items),
            "blocked": len(report.blocked_items),
            "attention": len(report.attention_items),
            "summary_counts": report.summary,
            "inspect": disclosure_cmd("ecc signoff inspect", ctx.project, ctx.run_id),
        },
    )


def _design_name(workspace) -> str:
    design = getattr(workspace, "design", None)
    name = getattr(design, "name", "") if design is not None else ""
    if name:
        return name

    parameters = getattr(getattr(workspace, "parameters", None), "data", None)
    if isinstance(parameters, dict):
        return parameters.get("design") or parameters.get("Design") or "design"

    from chipcompiler.data.workspace.config import load_workspace_config

    try:
        parameters = load_workspace_config(workspace.directory)
    except (OSError, ValueError):
        return "design"
    return parameters.get("design") or "design"


def summary(command_input, ctx: CommandContext) -> CommandResult:
    workspace, failure = resolve_loaded_workspace(command_input, ctx)
    if failure is not None:
        return failure

    from chipcompiler.engine.signoff import generate_text_report

    try:
        content = generate_text_report(workspace)
    except Exception as exc:
        return CommandResult.err([error_record("report_failed", reason=str(exc))])

    design = _design_name(workspace)
    return _write_report(
        "summary",
        f"{design}_design_summary.txt",
        content,
        command_input,
        ctx,
        extra={"design": design},
    )


def _resolve_workspace_dir(command_input, ctx: CommandContext) -> str:
    """Resolve the workspace directory without loading a Workspace.

    `report step` previews current artifacts only; load_workspace would
    append a workspace log file on every invocation.
    Error records match resolve_command_workspace's contract. Unlike the
    loaded variant, the conflict check uses the resolved ctx.run_id, so a
    run selected via ecc.toml or the manifest also conflicts with
    --workspace.
    """
    if ctx.manifest_error:
        # A selection error is not a missing workspace: report it under its
        # own code instead of pointing the user at `ecc run`.
        from chipcompiler.cli.core.records import manifest_error_record

        raise CommandError([manifest_error_record(ctx.manifest_error)])
    workspace_dir, error = resolve_workspace_path(
        command_input.workspace, ctx.project, ctx.run_id, ctx.run_dir
    )
    if error is not None:
        raise CommandError([error])
    assert workspace_dir is not None
    return workspace_dir


@command_handler
def step(command_input, ctx: CommandContext) -> CommandResult:
    workspace_dir = _resolve_workspace_dir(command_input, ctx)

    from chipcompiler.cli.inspection.step_view import (
        SECTIONS,
        available_step_tokens,
        build_step_detail_records,
        build_step_overview_records,
    )

    invalid = [s for s in command_input.sections if s not in SECTIONS]
    if invalid:
        return CommandResult.err(
            [
                error_record(
                    "invalid_section",
                    reason=f"unknown section(s): {', '.join(invalid)}",
                    sections=list(SECTIONS),
                )
            ]
        )
    if command_input.sections and command_input.step is None:
        return CommandResult.err(
            [error_record("section_requires_step", reason="--section needs a step token")]
        )

    if command_input.step is None:
        return CommandResult.ok(build_step_overview_records(workspace_dir, ctx.project, ctx.run_id))

    records = build_step_detail_records(
        workspace_dir,
        command_input.step,
        command_input.sections or SECTIONS[:3],
        ctx.project,
        ctx.run_id,
    )
    if records is None:
        return CommandResult.err(
            [
                error_record(
                    "unknown_step",
                    step=command_input.step,
                    available=available_step_tokens(workspace_dir),
                    inspect=disclosure_cmd("ecc report step", ctx.project, ctx.run_id),
                )
            ]
        )
    return CommandResult.ok(records)
