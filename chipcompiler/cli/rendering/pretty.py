import json
import os
import sys

from chipcompiler.cli.core.records import enrich_error_record
from chipcompiler.cli.core.types import OutputMode

# --- ANSI constants ---

BOLD = "\x1b[1m"
DIM = "\x1b[2m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
BLUE = "\x1b[34m"
CYAN = "\x1b[36m"
RESET = "\x1b[0m"

# --- Color gating ---


def supports_color(file=None, env=None, mode=None):
    if env is None:
        env = os.environ
    if mode is not None and mode != OutputMode.TEXT:
        return False
    target = file or sys.stdout
    if not hasattr(target, "isatty") or not target.isatty():
        return False
    if env.get("NO_COLOR") is not None:
        return False
    return env.get("TERM", "") != "dumb"


def style(text, code, *, enabled=True):
    if not enabled:
        return text
    return f"{code}{text}{RESET}"


# --- Display key normalization ---


def display_key(key):
    k = key[:-4] if key.endswith("_cmd") else key
    return k.replace("_", " ")


# --- Value formatting ---


# --- Pretty block rendering ---


def render_header(tag, *, color=True):
    return style(f"[{tag}]", BOLD, enabled=color)


def render_field(label, value, *, color=True, dim_label=False):
    if dim_label:
        return f"  {style(label + ':', DIM, enabled=color)} {value}"
    return f"  {label}: {value}"


def _display_value(value):
    """A record value as text, without Python literals."""
    if isinstance(value, bool):
        return "true" if value else "false"
    scalars = isinstance(value, (list, tuple)) and all(
        isinstance(item, (str, int, float)) for item in value
    )
    if scalars and value:
        return ", ".join(str(item) for item in value)
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


def render_generic_block(records, file=None, *, color=True, tag=None):
    """Render records as a generic pretty block."""
    target = file or sys.stdout
    first = records[0] if records else {}

    header_tag = tag or _infer_tag(first)
    target.write(f"{render_header(header_tag, color=color)}\n")

    for record in records:
        for key, value in record.items():
            if value is None:
                continue
            dk = display_key(key)
            target.write(f"  {dk}: {_display_value(value)}\n")

    target.write("\n")


def _infer_tag(record):
    for key in ("status", "workspace_id", "run", "project", "kind"):
        if key in record:
            return key
    return "result"


# --- Status-specific color helpers ---

_STATUS_COLORS = {
    "success": GREEN,
    "clean": GREEN,
    "checked": GREEN,
    "created": GREEN,
    "pass": GREEN,
    "set": GREEN,
    "failed": RED,
    "fail": RED,
    "missing": RED,
    "corrupt": RED,
    "error": RED,
    "unknown_step": RED,
    "invalid": RED,
    "warning": YELLOW,
    "incomplete": YELLOW,
    "running": YELLOW,
    "orphaned": RED,
    "archived": DIM,
    "ongoing": YELLOW,
    "pending": YELLOW,
    "partial": YELLOW,
}


def status_style(status_text, *, color=True):
    code = _STATUS_COLORS.get(status_text)
    if code and color:
        return style(status_text, code, enabled=True)
    return status_text


# --- Command-specific pretty renderers ---


def render_init(records, file=None, *, color=True):
    target = file or sys.stdout
    r = records[0]
    target.write(f"{render_header('init', color=color)}\n")
    target.write(f"  project: {r.get('project', '')}\n")
    target.write(f"  status: {status_style(r.get('status', ''), color=color)}\n")
    target.write(f"  path: {r.get('path', '')}\n")
    _render_disclosure_fields(target, r, color)
    target.write("\n")


def render_check(records, file=None, *, color=True):
    target = file or sys.stdout
    first = records[0]

    if first.get("kind") == "error" or first.get("status") == "fail":
        target.write(f"{render_header('check', color=color)}\n")
        for r in records:
            reason = r.get("reason", r.get("error", ""))
            status = "warning" if r.get("kind") == "warning" else "fail"
            target.write(f"  {status_style(status, color=color)} {reason}\n")
            if r.get("inspect"):
                target.write(
                    render_field("inspect", r["inspect"], color=color, dim_label=True) + "\n"
                )
        target.write("\n")
        return

    target.write(f"{render_header('check', color=color)}\n")
    r = records[0]
    target.write(f"  project: {r.get('project', '')}\n")
    target.write(f"  status: {status_style(r.get('status', ''), color=color)}\n")
    target.write(f"  config: {r.get('config', '')}\n")
    if r.get("no_clock"):
        budget = (
            f", budget {r['no_clock_budget_ns']:g} ns ({r['no_clock_budget_source']})"
            if "no_clock_budget_ns" in r
            else ""
        )
        target.write(f"  no clock: {r.get('no_clock_source', '')}{budget}\n")
    _render_disclosure_fields(target, r, color, skip=("config",))

    for r in records[1:]:
        if r.get("kind") == "warning":
            message = r.get("reason") or r.get("warning") or ""
            target.write(
                f"  {style('warning', YELLOW if color else None, enabled=color)}: {message}\n"
            )
            continue
        label = r.get("check", "")
        st = r.get("status", "")
        target.write(f"  {label}: {status_style(st, color=color)}\n")
        if r.get("path"):
            target.write(f"    path: {r['path']}\n")
        if r.get("inspect"):
            # Below the check it belongs to, not beside the project's own.
            field = render_field("inspect", r["inspect"], color=color, dim_label=True)
            target.write(f"  {field}\n")

    target.write("\n")


def render_run_summary(records, file=None, *, color=True):
    target = file or sys.stdout
    # Layer warnings may precede the workspace record; the summary describes
    # the workspace, not the first record.
    r = next((rec for rec in records if "workspace_id" in rec), records[0])
    st = r.get("status", "")
    tag = "workspace"
    target.write(f"{render_header(tag, color=color)}\n")
    for warning in (rec for rec in records if rec.get("kind") == "warning"):
        message = warning.get("reason") or warning.get("warning") or ""
        if warning.get("steps"):
            message = f"{', '.join(warning['steps'])}: {message}"
        elif warning.get("step"):
            message = f"{warning['step']}: {message}"
        target.write(f"  {style('warning', YELLOW if color else None, enabled=color)}: {message}\n")
    target.write(f"  workspace id: {r.get('workspace_id', '')}\n")
    target.write(f"  status: {status_style(st, color=color)}\n")
    target.write(f"  workspace: {r.get('workspace', '')}\n")
    if r.get("failed_step"):
        kind = f" ({r['failure_kind']})" if r.get("failure_kind") else ""
        target.write(f"  failed step: {r['failed_step']}{kind}\n")
    _render_failure(target, r, color, indent="  ")
    _render_disclosure_fields(target, r, color)
    target.write("\n")


def render_status(records, file=None, *, color=True):
    target = file or sys.stdout
    first = records[0]

    if first.get("kind") == "error":
        render_generic_block(records, file=file, color=color, tag="status")
        return

    st = first.get("status", "")
    target.write(f"{render_header('status', color=color)}\n")
    target.write(f"  workspace id: {first.get('workspace_id', '')}\n")
    target.write(f"  status: {status_style(st, color=color)}\n")
    if first.get("run_state", "idle") != "idle" or first.get("archived"):
        for key in ("run_state", "pid", "runtime_issue", "archived"):
            if key in first:
                target.write(f"  {display_key(key)}: {_display_value(first[key])}\n")
    if first.get("workspace"):
        target.write(f"  workspace: {first['workspace']}\n")
    _render_disclosure_fields(target, first, color, skip=("workspace_id",))

    step_records = [r for r in records if "step" in r]
    if step_records:
        target.write("\n")
        target.write(
            f"  {style('steps', CYAN if color else None, enabled=color)}:\n"
            if color
            else "  steps:\n"
        )
        for r in step_records:
            step = r.get("step", "")
            tool = r.get("tool", "")
            st = r.get("status", "")
            runtime = r.get("runtime", "") or ""
            step_label = style(step, CYAN, enabled=color) if color else step
            status_label = status_style(st, color=color)
            line = f"    {step_label} ({tool}) {status_label}"
            if runtime:
                line += f" {runtime}"
            if r.get("stale"):
                line += f" {style('stale', YELLOW, enabled=color) if color else 'stale'}"
            target.write(f"{line}\n")
            if r.get("stale_from"):
                label = style("stale from:", DIM, enabled=color) if color else "stale from:"
                target.write(f"      {label} {', '.join(r['stale_from'])}\n")
            _render_failure(target, r, color, indent="      ")
            for code in r.get("notices") or []:
                label = style("notice:", YELLOW, enabled=color) if color else "notice:"
                target.write(f"      {label} {code}\n")
            _render_step_disclosure(target, r, color)

    target.write("\n")


def render_config(records, file=None, *, color=True):
    target = file or sys.stdout
    first = records[0]

    if first.get("kind") == "error":
        render_generic_block(records, file=file, color=color, tag="config")
        return

    if first.get("config_status") == "none":
        target.write(f"{render_header('config', color=color)}\n")
        msg = (
            f"  No configuration for step {first.get('step', '')}.\n"
            if first.get("step")
            else "  No configuration found.\n"
        )
        target.write(msg)
        target.write("\n")
        return

    target.write(f"{render_header('config', color=color)}\n")

    current_scope = None
    for r in records:
        scope = r.get("scope", "")
        if scope != current_scope:
            if current_scope is not None:
                target.write("\n")
            current_scope = scope
            scope_label = style(scope, CYAN, enabled=color) if color else scope
            target.write(f"  {scope_label}:\n")

        config = r.get("config", r.get("key", ""))
        value = r.get("value", "")
        source = r.get("source", "")

        if r.get("kind") == "param":
            target.write(f"    {config}: {value}")
            if source and source != "default":
                target.write(f"  ({source})")
            target.write("\n")
        elif scope == "step":
            target.write(f"    {config} ({r.get('role', '')})\n")
            target.write(f"      path: {r.get('path', '')}\n")
        else:
            target.write(f"    {config}: {value}")
            if source:
                target.write(f"  ({source})")
            target.write("\n")

        if r.get("inspect"):
            target.write(render_field("inspect", r["inspect"], color=color, dim_label=True) + "\n")

    target.write("\n")


def render_diagnostic_block(target, diagnostic, *, color=True):
    for key in ("summary", "confidence", "substage", "cause_step", "recovery_start_step", "hint"):
        if diagnostic.get(key):
            target.write(
                render_field(display_key(key), diagnostic[key], color=color, dim_label=True) + "\n"
            )
    for action in diagnostic.get("actions", []):
        label = action.get("label_fallback")
        if label:
            target.write(
                render_field(
                    label, action.get("cli_command") or action.get("ui_target", ""), color=color
                )
                + "\n"
            )


def render_error(records, file=None, *, color=True):
    target = file or sys.stdout
    target.write(f"{render_header('error', color=color)}\n")
    for raw in records:
        record = enrich_error_record(raw)
        error = record.get("error", record.get("kind", "error"))
        reason = record.get("reason", "")
        target.write(f"  {style(error, RED, enabled=color)}")
        if reason:
            target.write(f" {reason}")
        target.write("\n")
        for key, value in record.items():
            if key in ("kind", "error", "reason"):
                continue
            if value is None:
                continue
            if key in ("failure", "diagnostic") and isinstance(value, dict):
                render_diagnostic_block(target, value, color=color)
                continue
            dk = display_key(key)
            target.write(render_field(dk, value, color=color, dim_label=True) + "\n")
    target.write("\n")


# --- Internal helpers ---


def _render_disclosure_fields(target, record, color, *, skip=()):
    for key in sorted(record.keys()):
        if key in skip:
            continue
        if not key.endswith("_cmd") and key not in (
            "inspect",
            "check",
            "run",
            "start_cmd",
            "log",
            "config",
        ):
            continue
        value = record.get(key)
        if not value:
            continue
        label = display_key(key)
        target.write(render_field(label, value, color=color, dim_label=True) + "\n")


def _render_failure(target, record, color, *, indent):
    """Why a step failed: the reason and where the step log shows it."""
    for key, label in (("reason", "reason:"), ("reason_log", "at:"), ("hint", "hint:")):
        if record.get(key):
            shown = style(label, RED if key == "reason" else DIM, enabled=color) if color else label
            target.write(f"{indent}{shown} {record[key]}\n")


def _render_step_disclosure(target, record, color, indent="      "):
    for key in ("log_cmd", "log", "config", "start_cmd", "inspect"):
        value = record.get(key)
        if not value:
            continue
        label = display_key(key)
        dim_label = style(f"{label}:", DIM, enabled=color) if color else f"{label}:"
        target.write(f"{indent}{dim_label} {value}\n")


# ---------------------------------------------------------------------------
# Pretty rendering for param and signoff commands
# ---------------------------------------------------------------------------


def render_workspace_list_text(records, file=None):
    target = file or sys.stdout
    if not records:
        print("No workspaces declared.", file=target)
        return
    for record in records:
        tags = " [default]" if record["default"] else ""
        if record.get("run_state") == "running" and record.get("pid"):
            tags += f" [pid={record['pid']}]"
        elif record.get("run_state") == "running_remote":
            tags += " [remote]"
        print(f"{record['workspace_id']} ({record['status']}){tags}  {record['path']}", file=target)
        for key in ("runtime_issue", "reconcile_cmd"):
            if record.get(key):
                print(f"  {display_key(key)}: {record[key]}", file=target)


def render_param_list_text(records, file=None):
    target = file or sys.stdout
    groups: dict[str, list] = {}
    for r in records:
        g = r.get("group", "")
        groups.setdefault(g, []).append(r)

    for group_name, group_records in groups.items():
        print(f"  {group_name}", file=target)
        for r in group_records:
            val = r.get("value")
            src = r.get("source", "default")
            line = f"    {r['param']:30s} {val}"
            if src != "default":
                line += f"  ({src})"
            print(line, file=target)


def render_param_show_text(records, file=None):
    target = file or sys.stdout
    r = records[0]

    print(f"  {r['param']}", file=target)
    for field in (
        "value",
        "default",
        "source",
        "type",
        "applies",
        "maps_to",
        "config_target",
        "pdk_target",
        "description",
        "range",
        "choices",
        "unit",
        "inspect",
        "set",
        "run",
    ):
        val = r.get(field)
        if val is not None:
            label = field.replace("_", " ")
            print(f"    {label:14s} {val}", file=target)


def _param_scope_label(record: dict) -> str:
    if record.get("source") == "workspace" or record.get("scope") == "workspace":
        workspace = record.get("workspace_id") or record.get("workspace") or ""
        return f"workspace {workspace}" if workspace else "workspace"
    return str(record.get("source") or "ecc.toml")


def render_param_set_text(records, file=None):
    target = file or sys.stdout
    warnings = [r for r in records if r.get("kind") == "warning"]
    actions = [r for r in records if r.get("kind") != "warning"]
    for warning in warnings:
        code = warning.get("warning", "warning")
        reason = warning.get("reason", "")
        print(f"  warning ({code}): {reason}" if reason else f"  warning: {code}", file=target)
    if len(actions) != 1:
        if actions:
            from chipcompiler.cli.rendering.text import render_text

            render_text(tuple(actions), file=target)
        return
    r = actions[0]
    status = r.get("status", "")
    location = _param_scope_label(r)
    if status == "set":
        print(f"  set {r['param']} = {r['value']} ({location})", file=target)
    elif status == "no_override":
        suffix = f" ({location})" if r.get("workspace") else ""
        print(f"  {r['param']}: no override to remove{suffix}", file=target)
    elif status == "unset":
        if r.get("source") == "workspace":
            print(f"  unset {r['param']} (restored {r['value']} in {location})", file=target)
        else:
            print(f"  unset {r['param']} (now default: {r['value']})", file=target)
    elif status == "applied":
        if r.get("scope") == "workspace":
            rev = r.get("workspace_revision")
            rev_suffix = f" (revision {rev})" if rev is not None else ""
            print(f"  applied parameters to {location}{rev_suffix}", file=target)
        else:
            changed = r.get("changed", "")
            detail = f": {changed}" if changed else ""
            print(f"  applied parameters ({location}){detail}", file=target)
    else:
        from chipcompiler.cli.rendering.text import render_text

        render_text((r,), file=target)
        return
    if r.get("from_step"):
        print(f"    from step: {r['from_step']}", file=target)
    if "invalidated_steps" in r:
        steps = r["invalidated_steps"]
        inv = ", ".join(steps) if isinstance(steps, (list, tuple)) and steps else "none"
        print(f"    invalidated steps: {inv}", file=target)
    if r.get("registered_workspaces"):
        print(f"    registered workspaces: {r['registered_workspaces']}", file=target)
    if r.get("workspace_hint"):
        print(f"    note: {r['workspace_hint']}", file=target)


def render_param_diff_text(records, file=None):
    target = file or sys.stdout
    if len(records) == 1 and records[0].get("diff_status") == "clean":
        print("  No overrides.", file=target)
        return
    for r in records:
        # A project override is compared with the default, a workspace override
        # with the value the workspace had before it (its baseline).
        previous = r["default"] if "default" in r else r.get("baseline")
        print(f"  {r['param']:30s} {r['value']} (was {previous}, {r['source']})", file=target)


def render_signoff_inspect_text(records, file=None):
    target = file or sys.stdout
    summary = records[0]
    print("[signoff]", file=target)
    print(f"  status    : {summary['status']}", file=target)
    print(f"  workspace : {summary['workspace']}", file=target)
    print(f"  export    : {summary['export']}", file=target)
    print(f"  report    : {summary['report']}", file=target)
    groups = [r for r in records[1:] if "group" in r]
    if groups:
        print(file=target)
        print("  groups:", file=target)
        for group in groups:
            counts = ""
            if group.get("available") is not None:
                counts = f"  ({group['available']}/{group['expected']})"
            print(f"    {group['group']:14s} {group['status']:9s}{counts}", file=target)
    risks = [r for r in records[1:] if "risk" in r]
    if risks:
        print(file=target)
        print("  risks:", file=target)
        for risk in risks:
            print(f"    [{risk['risk']:7s}] {risk['title']}", file=target)
            if risk.get("reason"):
                print(f"              {risk['reason']}", file=target)


def render_signoff_check_text(records, file=None):
    target = file or sys.stdout
    summary = records[0]
    print("[signoff check]", file=target)
    print(f"  status    : {summary['status']}", file=target)
    print(f"  profile   : {summary['profile']}", file=target)
    print(f"  workspace : {summary['workspace']}", file=target)
    for record in records[1:]:
        print(f"    {record['gate']:18s} {record['status']:7s} {record['reason']}", file=target)


def _format_nightly_date(yyyymmdd):
    return f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"


def render_check_update_text(records, file=None, *, color=True):
    from chipcompiler.update_check import STATUS_UP_TO_DATE

    target = file or sys.stdout
    record = records[0]

    latest = record.get("latest") or {}
    channel = "alpha" if latest and not latest.get("date") else "nightly"
    current = record.get("current_version", "")
    build_date = record.get("current_build_date")
    commit = record.get("current_commit")
    if build_date and commit:
        current = f"{current} ({channel} {_format_nightly_date(build_date)}, g{commit[:7]})"

    lines = [f"Current version : {current}"]
    if latest:
        label = latest.get("ecc_version") or latest.get("tag") or ""
        if latest.get("date"):
            label += f" ({_format_nightly_date(latest['date'])})"
        lines.append(f"Latest {channel:<9}: {label}")
    status = str(record.get("status", "")).replace("_", " ")
    lines.append(f"Status          : {status_style(status, color=color)}")
    print("\n".join(lines), file=target)
    _render_disclosure_fields(target, record, color)
    if record.get("status") != STATUS_UP_TO_DATE:
        print(file=target)
        print(f"Get the latest {channel} build:", file=target)
        for url in record.get("installer_urls", ()):
            print(f"  {url}", file=target)
