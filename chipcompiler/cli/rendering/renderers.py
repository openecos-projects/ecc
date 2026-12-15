import json
import os
import sys
from collections.abc import Callable
from typing import Protocol

from chipcompiler.cli.core.inputs import LogInput
from chipcompiler.cli.core.invocation import CommandInput
from chipcompiler.cli.core.line_records import serialize_line_records
from chipcompiler.cli.core.types import CommandContext, CommandResult, OutputMode
from chipcompiler.cli.rendering.compare import render_compare_run_text
from chipcompiler.cli.rendering.flow_selection_view import (
    render_flow_edit_text,
    render_flow_status_text,
)
from chipcompiler.cli.rendering.pretty import (
    render_check,
    render_check_update_text,
    render_config,
    render_error,
    render_init,
    render_param_diff_text,
    render_param_list_text,
    render_param_set_text,
    render_param_show_text,
    render_run_summary,
    render_signoff_check_text,
    render_signoff_inspect_text,
    render_status,
    render_workspace_list_text,
)
from chipcompiler.cli.rendering.project_matrix import render_project_plain, render_project_text
from chipcompiler.cli.rendering.render import render_result


class Renderer(Protocol):
    def __call__(
        self,
        result: CommandResult,
        ctx: CommandContext,
        command_input: CommandInput,
        *,
        color: bool,
    ) -> None: ...


RendererKey = tuple[str, OutputMode]
PrettyRenderer = Callable[..., None]
PlainTextRenderer = Callable[[tuple[dict, ...]], None]


def render_command_result(
    command: str,
    render_key: str,
    result: CommandResult,
    ctx: CommandContext,
    command_input: CommandInput,
    *,
    color: bool,
) -> None:
    renderer = RENDERERS.get((render_key, ctx.output_mode))
    if renderer is not None:
        renderer(result, ctx, command_input, color=color)
        return

    render_result(result, ctx.output_mode, command=command, color=color)


def _pretty(render_text: PrettyRenderer) -> Callable[..., None]:
    """Adapt a pretty.py renderer (records, file=None, *, color=True) to the registry."""

    def renderer(
        result: CommandResult,
        ctx: CommandContext,
        command_input: CommandInput,
        *,
        color: bool,
    ) -> None:
        records = result.records
        if not records:
            return
        if result.exit_code != 0 and records[0].get("kind") == "error":
            render_error(records, color=color)
            return
        render_text(records, color=color)

    return renderer


def _plain_text(
    render_text: PlainTextRenderer, *, render_empty: bool = False
) -> Callable[..., None]:
    """Adapt a plain text renderer (records, file=None) to the registry."""

    def renderer(
        result: CommandResult,
        ctx: CommandContext,
        command_input: CommandInput,
        *,
        color: bool,
    ) -> None:
        records = result.records
        if not records and not render_empty:
            return
        if result.exit_code != 0 and records and records[0].get("kind") == "error":
            render_error(records, color=color)
            return
        render_text(records)

    return renderer


def _render_line_records(
    result: CommandResult,
    ctx: CommandContext,
    command_input: CommandInput,
    *,
    color: bool,
) -> None:
    if result.exit_code != 0:
        # Narrow-query failures must leave stdout clean (§6.2).
        render_result(result, OutputMode.PLAIN, file=sys.stderr)
        return
    print(serialize_line_records(result.records), end="")


def _render_report_step_text(
    result: CommandResult,
    ctx: CommandContext,
    command_input: CommandInput,
    *,
    color: bool,
) -> None:
    from chipcompiler.cli.inspection.step_view import (
        render_step_detail_text,
        render_step_overview_text,
    )

    if result.exit_code != 0:
        render_error(result.records, color=color)
        return
    if result.records and result.records[0].get("view") == "overview":
        render_step_overview_text(result.records)
    else:
        render_step_detail_text(result.records)


def _render_log_text(
    result: CommandResult,
    ctx: CommandContext,
    command_input: CommandInput,
    *,
    color: bool,
) -> None:
    from chipcompiler.cli.inspection.log_view import (
        render_events_pretty,
        render_log_listing_pretty,
        render_log_matches_pretty,
        render_log_pretty,
        tail_lines_for_log,
    )
    from chipcompiler.cli.rendering.pretty import render_generic_block

    if not isinstance(command_input, LogInput):
        raise TypeError("log renderer requires LogInput")

    if result.exit_code != 0:
        render_error(result.records, color=color)
        return

    records = result.records
    if not records:
        return

    first = records[0]

    if "log_status" in first or "status" in first:
        render_generic_block(records, color=color, tag="log")
        return

    if command_input.events:
        render_events_pretty(list(records), color=color)
        return

    if command_input.errors:
        render_log_matches_pretty(list(records), color=color)
        return

    if "line_no" in first:
        inspect_cmd = first.get("inspect_cmd", "")
        current_source = None
        current_lines = []
        current_step = first["step"]
        for rec in records:
            src = rec["source"]
            if src != current_source:
                if current_source is not None:
                    render_log_pretty(
                        current_step,
                        current_source,
                        current_lines,
                        inspect_cmd,
                        color=color,
                    )
                current_source = src
                current_lines = []
            current_lines.append(rec["line"])
        if current_source is not None:
            render_log_pretty(
                current_step,
                current_source,
                current_lines,
                inspect_cmd,
                color=color,
            )
        return

    tail_map = None
    if ctx.run_dir:
        tail_map = {}
        for rec in records:
            source = rec.get("source") or rec.get("log", "")
            if not source:
                continue
            full_path = os.path.join(ctx.run_dir, source)
            lines = tail_lines_for_log(full_path)
            if lines:
                tail_map[source] = lines

    render_log_listing_pretty(list(records), color=color, tail_map=tail_map)


def _render_log_plain(
    result: CommandResult,
    ctx: CommandContext,
    command_input: CommandInput,
    *,
    color: bool,
) -> None:
    from chipcompiler.cli.inspection.log_view import render_log_records_plain

    records = result.records
    if not records:
        return

    if any("line_no" in record for record in records) or "failure_kind" in records[0]:
        render_log_records_plain(records)
        return

    render_result(result, OutputMode.PLAIN)


def _show_edit(records):
    record = records[0]
    if "tcl" in record:
        print(record["tcl"], end="")
    else:
        print(json.dumps(record, indent=2))


RENDERERS: dict[RendererKey, Renderer] = {
    ("edit:show", OutputMode.TEXT): _plain_text(_show_edit),
    ("workspace:list", OutputMode.TEXT): _plain_text(render_workspace_list_text, render_empty=True),
    ("report:project", OutputMode.TEXT): render_project_text,
    ("report:project", OutputMode.PLAIN): render_project_plain,
    ("compare:run", OutputMode.TEXT): _pretty(render_compare_run_text),
    ("init", OutputMode.TEXT): _pretty(render_init),
    ("check", OutputMode.TEXT): _pretty(render_check),
    ("run", OutputMode.TEXT): _pretty(render_run_summary),
    ("status", OutputMode.TEXT): _pretty(render_status),
    ("check-update", OutputMode.TEXT): _pretty(render_check_update_text),
    ("config", OutputMode.TEXT): _pretty(render_config),
    ("param:list", OutputMode.TEXT): _plain_text(render_param_list_text),
    ("param:catalog", OutputMode.PLAIN): _render_line_records,
    ("param:workspace:list", OutputMode.PLAIN): _render_line_records,
    ("flow:list", OutputMode.PLAIN): _render_line_records,
    ("flow:show", OutputMode.PLAIN): _render_line_records,
    ("flow:status", OutputMode.TEXT): _pretty(render_flow_status_text),
    ("flow:edit", OutputMode.TEXT): _pretty(render_flow_edit_text),
    ("param:show", OutputMode.TEXT): _plain_text(render_param_show_text),
    ("param:set", OutputMode.TEXT): _plain_text(render_param_set_text),
    ("param:unset", OutputMode.TEXT): _plain_text(render_param_set_text),
    ("param:apply", OutputMode.TEXT): _plain_text(render_param_set_text),
    ("param:diff", OutputMode.TEXT): _plain_text(render_param_diff_text),
    ("signoff:inspect", OutputMode.TEXT): _plain_text(render_signoff_inspect_text),
    ("signoff:check", OutputMode.TEXT): _plain_text(render_signoff_check_text),
    ("report:step", OutputMode.TEXT): _render_report_step_text,
    ("log", OutputMode.TEXT): _render_log_text,
    ("log", OutputMode.PLAIN): _render_log_plain,
}
