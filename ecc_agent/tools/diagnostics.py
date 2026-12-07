"""Normalize structured step failure and notice evidence for MCP."""

import re
import tomllib
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

from ecc_agent.mcp.registry import Arguments, ToolError
from ecc_agent.policy import PathGuard

from .runner import EccSubprocessRunner

_LEVEL = {"info": 0, "warning": 1, "error": 2}
_CLOCK_FIX = re.compile(
    r"\b(?:fix|add|define|enable|repair|rebuild)\b.*"
    r"\b(?:missing clock|clock port|clock[-_ ]tree|cts)\b"
    r"|\b(?:run|rerun)\s+(?:cts|clock[-_ ]tree)\b"
    r"|\becc\s+run\b.*--(?:step|only|from|to)[= ]+(?:cts|clock[-_ ]tree)\b"
    r"|\bmissing (?:clock[-_ ]tree|cts)\b",
    re.IGNORECASE,
)


def clock_settings(data: Arguments) -> tuple[bool | None, float | None]:
    flow, design = data.get("flow"), data.get("design")
    no_clock = flow.get("no_clock") if isinstance(flow, dict) else None
    if no_clock is None:
        no_clock = data.get("no_clock", data.get("noClock"))
    frequency = design.get("frequency_mhz") if isinstance(design, dict) else None
    if frequency is None:
        frequency = data.get("design.frequency_mhz", data.get("frequency_mhz"))
    return (
        no_clock if isinstance(no_clock, bool) else None,
        float(frequency)
        if isinstance(frequency, (int, float))
        and not isinstance(frequency, bool)
        and 1e-6 <= frequency <= 10000
        else None,
    )


def read_clock_config(path: Path) -> tuple[bool | None, float | None]:
    with suppress(OSError, ValueError), path.open("rb") as stream:
        return clock_settings(tomllib.load(stream))
    return None, None


def _add_clockless_fields(
    result: Arguments,
    status_settings: list[tuple[bool | None, float | None]],
    workspace: Path,
    project_config: Path,
) -> None:
    settings = [clock_settings(result), *status_settings]
    guard = PathGuard(workspace)
    for relative in ("home/params.toml", "params.toml"):
        with suppress(ValueError):
            settings.append(read_clock_config(guard.resolve_unlinked(relative)))
    settings.append(read_clock_config(project_config))
    no_clock = next((enabled for enabled, _ in settings if enabled is not None), None)
    if no_clock is None:
        return
    result.setdefault("no_clock", no_clock)
    if not no_clock:
        return

    frequency = next((freq for _, freq in settings if freq is not None), None)
    budget = result.get("no_clock_budget_ns")
    if frequency is not None:
        budget = 1000.0 / frequency
        source = "design.frequency_mhz"
    elif result.get("no_clock_budget_source") == "design.frequency_mhz" and (
        isinstance(budget, (int, float)) and not isinstance(budget, bool) and 0.1 <= budget <= 1e9
    ):
        source = "design.frequency_mhz"
    else:
        budget, source = 10.0, "default_100mhz"
    result.update(noClock=True, noClockBudgetNs=round(budget, 3), noClockBudgetSource=source)
    for key in ("next_actions", "nextActions"):
        if isinstance(actions := result.get(key), list):
            result[key] = [
                action
                for action in actions
                if not isinstance(action, str) or not _CLOCK_FIX.search(action)
            ]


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
    project_config: Path,
) -> None:
    status_settings = []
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
            status_settings.append(clock_settings(row))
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
    _add_clockless_fields(result, status_settings, workspace, project_config)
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
