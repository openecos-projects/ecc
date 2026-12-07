"""Normalize structured step failure and notice evidence for MCP."""

import tomllib
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard

from .runner import EccSubprocessRunner

_LEVEL = {"info": 0, "warning": 1, "error": 2}


def log_mode(args: Arguments) -> str | None:
    if args.get("events"):
        if args.get("errorsOnly"):
            raise ToolError("errorsOnly and events are mutually exclusive")
        return "events"
    if args.get("level"):
        raise ToolError("level requires events")
    if args.get("errorsOnly"):
        if not args.get("stepId"):
            raise ToolError("stepId is required when errorsOnly is enabled")
        return "errors"
    return None


def failure_record(row: Arguments) -> Arguments:
    failure = row.get("failure")
    raw = failure if isinstance(failure, dict) else {}
    if not raw and not row.get("failure_kind"):
        return {}
    return {
        "kind": raw.get("kind") or row.get("failure_kind"),
        "code": raw.get("code") or row.get("failure_code"),
        "reason": row.get("reason") or raw.get("reason") or raw.get("summary"),
        "reason_log": row.get("reason_log")
        or raw.get("reason_log")
        or raw.get("reasonLog")
        or raw.get("log"),
        "hint": raw.get("hint") or row.get("hint"),
        "evidence": raw.get("evidence", []),
    }


def step_notices(row: Arguments) -> Iterable[Arguments]:
    for notice in row.get("notice_details") or row.get("noticeDetails") or row.get("notices") or []:
        yield notice if isinstance(notice, dict) else {"code": notice, "level": "warning"}


def enrich_diagnosis(
    result: Arguments,
    runner: EccSubprocessRunner,
    project_args: list[str],
    workspace: Path,
) -> None:
    with suppress(OSError, ValueError):
        status = runner.run("status", *project_args, "--json")
        rows = status if isinstance(status, list) else []
        if isinstance(status, dict):
            rows = [status, *status["steps"]] if isinstance(status.get("steps"), list) else [status]
        failures = []
        notices = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            step = row.get("step") or row.get("stepId") or row.get("name")
            if step and (failure := failure_record(row)):
                failures.append({"step": step, **failure})
            if step:
                notices.extend({"step": step, **notice} for notice in step_notices(row))
            for key, value in row.items():
                if key == "no_clock" or key.startswith("no_clock_"):
                    result.setdefault(key, value)
        result.setdefault("stepFailures", failures)
        result.setdefault("notices", notices)
    if "no_clock" not in result:
        # Status may omit the workspace's persisted effective flow policy.
        with suppress(OSError, ValueError):
            config = PathGuard(workspace).resolve_unlinked("home/params.toml")
            with config.open("rb") as stream:
                flow = tomllib.load(stream).get("flow")
            if isinstance(flow, dict) and isinstance(flow.get("no_clock"), bool):
                result["no_clock"] = flow["no_clock"]
    with suppress(OSError, ValueError):
        events = runner.run(
            "log", *project_args, "--events", "--json", "--level", "warning", "--limit", "20"
        )
        if isinstance(events, list):
            records = [row for row in events if isinstance(row, dict) and "log_status" not in row]
            if records:
                result.setdefault("warningEvents", records)


def step_events(rows: Iterable[Arguments], args: Arguments) -> list[Arguments]:
    events = []
    for row in rows:
        step = row.get("stepId") or row.get("step") or row.get("name")
        if not step or (args.get("stepId") and args["stepId"].casefold() != step.casefold()):
            continue
        failure = failure_record(row)
        if failure or str(row.get("state", row.get("status", ""))).lower() == "failed":
            event = {"type": "step.finished", "level": "error", "step": step, "status": "failed"}
            if failure:
                event["failure"] = failure
            if excerpt := row.get("errorExcerpt"):
                event["excerpt"] = excerpt
            events.append(event)
        for notice in step_notices(row):
            events.append(
                {
                    "type": "step.notice",
                    "level": notice.get("level", "warning"),
                    "step": step,
                    "notice": notice,
                }
            )
    minimum = _LEVEL[args.get("level", "info")]
    return [row for row in events if _LEVEL.get(row["level"], 0) >= minimum][:30]
