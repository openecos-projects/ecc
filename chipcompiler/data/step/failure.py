"""The failure record a step that did not finish leaves in the ledger.

When a step ends Incomplete, its ledger record (``home/flow.json`` and the
step's ``state.json``) carries ``failure``: what kind of failure it was, one
line saying why, and the step-log lines that show it. Every consumer reads the
same record: ``ecc run`` / ``ecc status`` output, ECOS Studio and agents.

``kind`` is a stable code:

* ``tool_error``: the tool reported a failure;
* ``tool_crash``: the tool was killed by a signal (SIGSEGV, SIGABRT, ...);
* ``outputs_missing``: the tool finished but did not write the step outputs;
* ``cancelled``: the run was cancelled while the step ran;
* ``interrupted``: the ECC process running the step stopped before the step
  finished (killed, machine restarted); recorded when the run is reaped;
* ``engine_error``: ECC itself could not run or record the step;
* ``input_error``: a design input or setting is wrong (a recognized cause);
* ``missing_tool``: the step's tool is not installed (a recognized cause);
* ``gate_blocked``: the step did not run because the checklist of a step
  before it is blocked (``checklist_gate_failure``); the step keeps its state.

A failure whose cause ECC recognizes also has ``code`` and ``hint``, and the
kind of that cause (``chipcompiler.data.step.causes``). A likely cause keeps the
kind ECC observed, and its hint says that it is likely.
"""

import enum
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.diagnostics.model import RemediationAction, StructuredStepError, make_action
from chipcompiler.utility.json import JsonObject
from chipcompiler.utility.tool_log import (
    LeveledLine,
    LineLevel,
    LogErrors,
    LogMark,
    leveled_lines,
    line_level,
    log_errors,
    message_id,
    read_log_lines,
    strip_ansi,
)

#: Distinct error lines kept as evidence: the first and the last ones.
MAX_ERROR_LINES = 3
#: Warnings kept before a crash; a crash is often explained by an earlier warning.
MAX_CRASH_CLUES = 2
#: Log lines shown when the log has no error line.
MAX_TAIL_LINES = 3
MAX_TEXT_LENGTH = 300


class FailureKind(enum.StrEnum):
    TOOL_ERROR = "tool_error"
    TOOL_CRASH = "tool_crash"
    OUTPUTS_MISSING = "outputs_missing"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    ENGINE_ERROR = "engine_error"
    INPUT_ERROR = "input_error"
    MISSING_TOOL = "missing_tool"
    GATE_BLOCKED = "gate_blocked"


class FailureEvidence(TypedDict):
    line: int
    #: ``error``, ``crash`` or ``warning``; ``context`` for an ordinary line among the
    #: last lines of a log that has no error line.
    level: str
    text: str


class StepFailure(TypedDict):
    kind: str
    #: One line saying why the step failed: the first of the errors the log ends with,
    #: else ``message``, with such an error as a possible reason when it is not certain.
    summary: str
    #: What ECC observed (worker exit code, missing outputs, ...).
    message: str
    #: The step log, relative to the workspace.
    log: NotRequired[str]
    evidence: NotRequired[list[FailureEvidence]]
    #: A recognized cause: its stable code and what to do about it.
    code: NotRequired[str]
    hint: NotRequired[str]
    confidence: NotRequired[str]
    substage: NotRequired[str]
    cause_step: NotRequired[str]
    blocked_steps: NotRequired[list[str]]
    affected_steps: NotRequired[list[str]]
    recovery_start_step: NotRequired[str]
    facts: NotRequired[dict[str, object]]
    actions: NotRequired[list[RemediationAction]]


def step_failure(
    kind: FailureKind,
    message: str,
    *,
    log_file: str | os.PathLike | None,
    workspace_dir: str | os.PathLike,
    log_since: LogMark | None = None,
    resource_observation: Mapping[str, object] | None = None,
    substage: str | None = None,
    step_name: str | None = None,
    step_dir: Path | None = None,
    started_at: float = 0,
    no_clock: bool = False,
    structured_error: Mapping[str, object] | None = None,
) -> StepFailure:
    """The failure record of a step, with the evidence its log holds and its cause.

    *log_since* marks where the log ended before the attempt: an error of an
    earlier attempt is not the reason of this one.
    """
    failure: StepFailure = {"kind": kind.value, "summary": message, "message": message}
    if substage:
        failure["substage"] = substage
    if not structured_error and kind in (FailureKind.CANCELLED, FailureKind.INTERRUPTED):
        return failure
    lines = read_log_lines(log_file, log_since)
    leveled = list(leveled_lines(lines or []))
    errors = log_errors(leveled, len(lines or []))
    raw_rc: int | None = None
    if isinstance(resource_observation, Mapping):
        cand_rc = resource_observation.get("raw_returncode")
        if isinstance(cand_rc, int) and not isinstance(cand_rc, bool):
            raw_rc = cand_rc

    if lines is not None and log_file is not None:
        failure["log"] = _relative(Path(log_file), Path(workspace_dir))
        _add_log_evidence(failure, kind, lines, leveled, errors, raw_returncode=raw_rc)

    from chipcompiler.data.step.causes import recognize_cause
    from chipcompiler.diagnostics.pressure import classify_kill_oom
    from chipcompiler.diagnostics.rules.utilization import overflow_cause

    arb = JsonObject(resource_observation).get_obj("arbitration")
    arb_primary_code = arb.get_str("primary_code", None)
    arb_conf = arb.get_str("confidence")
    arb_timeout_code = (
        arb_primary_code
        if arb_primary_code
        in {
            "resource.step_timeout",
            "resource.job_timeout",
            "resource.wall_timeout",
            "resource.startup_timeout",
        }
        else None
    )
    arb_authoritative_code = (
        arb_primary_code
        if arb_primary_code
        and (
            arb_timeout_code is not None
            or arb_primary_code in {"tool.protocol_violation", "diagnostic.contract_invalid"}
            or (
                arb_conf == "confirmed"
                and arb_primary_code
                not in {
                    "tool.unclassified_failure",
                    "step.killed",
                    "resource.oom_killed",
                    "resource.out_of_memory",
                }
            )
        )
        else None
    )

    if structured_error:
        origin = StructuredStepError.from_dict(structured_error)
        # P0-14 / P0-15 / R8-09 / F12: Confirmed independent OOM and native fatal signals ALWAYS
        # outrank generic or conflicting structured errors (even when origin.kind == "tool_crash"),
        # and authoritative D5 timeout / contract / confirmed domain codes outrank generic crash
        # origins (`step.killed` / `tool.unclassified_failure`).
        oom_code, oom_conf, _ = classify_kill_oom(resource_observation)
        confirmed_oom = (oom_code == "resource.oom_killed" and oom_conf == "confirmed") or (
            arb_primary_code == "resource.oom_killed" and arb_conf == "confirmed"
        )
        fatal_sig = confirmed_fatal_signal(message, raw_returncode=raw_rc)
        crash_or_killed = (
            failure.get("kind") == FailureKind.TOOL_CRASH.value
            or was_killed(message, raw_returncode=raw_rc)
            or fatal_sig is not None
            or confirmed_oom
        )
        is_generic_origin = origin.code in {"step.killed", "tool.unclassified_failure"}
        use_authoritative_d5 = (
            not confirmed_oom
            and fatal_sig is None
            and (
                arb_timeout_code is not None
                or (arb_authoritative_code is not None and is_generic_origin)
            )
        )

        def _apply_recognized_cause(
            *,
            preserve_suppressed: bool = True,
        ) -> tuple[dict[str, object], list[RemediationAction], str | None] | None:
            cause = recognize_cause(
                message,
                lines or [],
                leveled,
                step_name=step_name,
                workspace_dir=Path(workspace_dir),
                step_dir=step_dir,
                started_at=started_at,
                no_clock=no_clock,
                resource_observation=resource_observation,
            )
            if cause is None:
                return None
            failure.update(code=cause.code, confidence=cause.confidence)
            if cause.kind is not None:
                failure["kind"] = cause.kind.value
            merged_facts = dict(cause.facts)
            if preserve_suppressed and origin.code and origin.code != cause.code:
                merged_facts.setdefault("suppressed_structured_code", origin.code)
            return merged_facts, cause.actions, cause.hint

        if confirmed_oom:
            applied = _apply_recognized_cause(preserve_suppressed=True)
            if applied is not None:
                facts, actions, hint = applied
            else:
                facts, actions, hint = {}, [], None
        elif fatal_sig is not None:
            sig_num, sig_name, sig_code = fatal_sig
            failure.update(
                kind=FailureKind.TOOL_CRASH.value,
                code=sig_code,
                confidence="confirmed",
            )
            facts = {
                "signal_number": sig_num,
                "signal_name": sig_name,
            }
            if origin.code and origin.code != sig_code:
                facts["suppressed_structured_code"] = origin.code
            actions, hint = [], None
        elif use_authoritative_d5:
            applied = _apply_recognized_cause(preserve_suppressed=True)
            if applied is not None:
                facts, actions, hint = applied
            else:
                facts, actions, hint = {}, [], None
        elif crash_or_killed and (origin.kind != FailureKind.TOOL_CRASH.value or is_generic_origin):
            applied = _apply_recognized_cause(preserve_suppressed=True)
            if applied is not None:
                facts, actions, hint = applied
            elif origin.kind == FailureKind.TOOL_CRASH.value:
                failure.update(
                    kind=origin.kind,
                    summary=origin.message,
                    code=origin.code,
                    confidence=origin.confidence,
                )
                if origin.substage:
                    failure["substage"] = origin.substage
                facts, actions, hint = origin.facts, origin.actions, origin.hint
            else:
                facts, actions, hint = {}, [], None
        else:
            failure.update(
                kind=origin.kind,
                summary=origin.message,
                code=origin.code,
                confidence=origin.confidence,
            )
            if origin.substage:
                failure["substage"] = origin.substage
            facts, actions, hint = origin.facts, origin.actions, origin.hint
    else:
        cause = recognize_cause(
            message,
            lines or [],
            leveled,
            step_name=step_name,
            workspace_dir=Path(workspace_dir),
            step_dir=step_dir,
            started_at=started_at,
            no_clock=no_clock,
            resource_observation=resource_observation,
        )
        if cause is None:
            return failure
        # Never allow a log-pattern INPUT_ERROR rule to overwrite a confirmed native crash or OOM
        crash_or_killed = (
            failure.get("kind") == FailureKind.TOOL_CRASH.value
            or was_killed(message, raw_returncode=raw_rc)
            or confirmed_fatal_signal(message, raw_returncode=raw_rc) is not None
        )
        if crash_or_killed and cause.kind == FailureKind.INPUT_ERROR:
            return failure
        failure.update(code=cause.code, confidence=cause.confidence)
        if cause.kind is not None:
            failure["kind"] = cause.kind.value
        facts, actions, hint = cause.facts, cause.actions, cause.hint
    # A structured domain code or confirmed arbitration may bypass the text rules.
    if (structured_error or arb_authoritative_code) and failure["kind"] in (
        FailureKind.TOOL_ERROR,
        FailureKind.INPUT_ERROR,
    ):
        overflow = overflow_cause(
            step_name,
            "\n".join([message, failure["summary"], *(line.text for line in errors.closing)]),
            Path(workspace_dir),
            code=failure.get("code", ""),
            prior=facts,
        )
        if overflow:
            failure.update(kind=FailureKind.INPUT_ERROR.value, code=overflow.code)
            facts, actions, hint = overflow.facts, overflow.actions, overflow.hint
    if facts:
        failure["facts"] = facts
    if actions:
        failure["actions"] = actions
        if restart := actions[0].get("rerun_from_step"):
            failure["recovery_start_step"] = restart
    if facts and isinstance(stage := facts.get("substage"), str):
        failure["substage"] = stage
    if hint:
        failure["hint"] = hint
    return failure


def _blocked_items(
    status: Mapping[str, Any], directory: object, workspace_dir: str | os.PathLike | None
) -> dict[str, dict[str, object]]:
    items = {str(name): {} for name in status.get("failed_items") or []}
    source = status.get("source")
    if isinstance(source, str) and Path(source).name == CHECKLIST_FILENAME:
        path = Path(source)
    elif isinstance(directory, (str, Path)):
        path = Path(directory) / CHECKLIST_FILENAME
    else:
        return items
    if not path.is_absolute() and workspace_dir is None:
        return items
    try:
        document = json.loads((Path(workspace_dir or ".") / path).read_text())
    except (OSError, ValueError):
        return items
    rows = document.get("checklist") if isinstance(document, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row.get("blocked"):
            items[row["id"]] = row
    return items


def checklist_gate_failure(
    prerequisite: Mapping[str, Any],
    *,
    blocked_step: str | None = None,
    downstream_steps: list[str] | None = None,
    workspace_dir: str | os.PathLike | None = None,
) -> StepFailure:
    name = str(prerequisite.get("name") or "the previous step")
    status = prerequisite.get("checklist_status") or prerequisite.get("checklist") or {}
    items = (
        _blocked_items(status, prerequisite.get("directory"), workspace_dir)
        if isinstance(status, Mapping)
        else {}
    )
    macro = next((key for key in items if key.startswith("manual.macro.placement")), None)
    if macro:
        name = "macro_placement"
        summary = (
            f"waiting for manual macro placement before {blocked_step or 'the next step'} can run"
        )
        code = "macro.manual_placement_required"
        hint = "Open Chip Viewer to place macros, save macro placements, and resume the flow."
        action = make_action(
            "open_macro_editor",
            "Place macros in Chip Viewer",
            ui_target="chip_viewer.macro_placement",
            cli_command="ecc chipview --step macro_placement",
            rerun_from_step=name,
        )
    else:
        blocked = ", ".join(items) or "its checklist is blocked"
        summary = _clip(f"blocked by the checklist of {name}: {blocked}")
        code = "checklist.prerequisite_blocked"
        hint = (
            f"The checklist of {name} blocks the steps after it; ecc report checklist "
            "shows why. Fix the cause and run the flow again."
        )
        action = make_action(
            "inspect_checklist", "Inspect the checklist", cli_command="ecc report checklist"
        )
    failure: StepFailure = {
        "kind": FailureKind.GATE_BLOCKED.value,
        "summary": summary,
        "message": summary,
        "code": code,
        "hint": hint,
        "cause_step": name,
        "recovery_start_step": name,
        "confidence": "confirmed",
        "actions": [action],
    }
    if macro:
        failure["facts"] = {"item": macro, **items[macro]}
    if blocked_step:
        failure["blocked_steps"] = [blocked_step]
    if downstream_steps:
        failure["affected_steps"] = downstream_steps
    return failure


def _add_log_evidence(
    failure: StepFailure,
    kind: FailureKind,
    lines: list[str],
    leveled: list[LeveledLine],
    errors: LogErrors,
    *,
    raw_returncode: int | None = None,
) -> None:
    """The summary and evidence lines of the step log."""
    if not errors.closing:
        # The tool went on after any error it printed: none of them is the reason.
        earlier = _last_distinct(errors.earlier, MAX_ERROR_LINES, key=lambda line: line.text)
        shown = [_evidence(line.line_no, line.level.value, line.text) for line in earlier]
        shown += [
            _evidence(line_no, _tail_level(text), text)
            for line_no, text in _tail(lines)
            if line_no not in {line.line_no for line in earlier}
        ]
        if shown:
            failure["evidence"] = shown
        return
    root = errors.closing[0]
    crash = next((line for line in errors.closing if line.level is LineLevel.CRASH), None)
    if crash is not None and kind in (FailureKind.TOOL_ERROR, FailureKind.OUTPUTS_MISSING):
        failure["kind"] = FailureKind.TOOL_CRASH.value
    raw_rc = raw_returncode if raw_returncode is not None else failure.get("raw_returncode")
    if crash is not None and not was_killed(failure["message"], raw_returncode=raw_rc):
        certain = True
    else:
        # A step that was killed, that finished without its outputs, or that ECC
        # itself stopped did not fail because its tool stopped on an error.
        certain = (
            kind in (FailureKind.TOOL_ERROR, FailureKind.TOOL_CRASH)
            and not was_killed(failure["message"], raw_returncode=raw_rc)
            and not errors.repeated
        )
    failure["summary"] = (
        _clip(root.text) if certain else f"{failure['message']} Possible reason: {_clip(root.text)}"
    )
    shown_lines = _first_and_last_distinct(errors.closing, MAX_ERROR_LINES)
    if crash is not None:
        warnings = [
            line
            for line in leveled
            if line.level is LineLevel.WARNING and line.line_no < crash.line_no
        ]
        clues = _last_distinct(warnings, MAX_CRASH_CLUES, key=lambda line: message_id(line.text))
        shown_lines = sorted([*clues, *shown_lines])
    failure["evidence"] = [
        _evidence(line.line_no, line.level.value, line.text) for line in shown_lines
    ]


_NON_NEGATIVE_EXIT_RE = re.compile(r"\bexited with code [0-9]+\b")
_FATAL_SIGNAL_PATTERNS: tuple[tuple[int, str, str, re.Pattern[str]], ...] = (
    (11, "SIGSEGV", "tool.segfault", re.compile(r"\bexited with code -11(?!\d)")),
    (6, "SIGABRT", "tool.abort", re.compile(r"\bexited with code -6(?!\d)")),
    (7, "SIGBUS", "tool.bus_error", re.compile(r"\bexited with code -7(?!\d)")),
    (8, "SIGFPE", "tool.floating_point_exception", re.compile(r"\bexited with code -8(?!\d)")),
    (4, "SIGILL", "tool.illegal_instruction", re.compile(r"\bexited with code -4(?!\d)")),
)

_FATAL_SIGNAL_BY_CODE: dict[int, tuple[int, str, str]] = {
    -11: (11, "SIGSEGV", "tool.segfault"),
    -6: (6, "SIGABRT", "tool.abort"),
    -7: (7, "SIGBUS", "tool.bus_error"),
    -8: (8, "SIGFPE", "tool.floating_point_exception"),
    -4: (4, "SIGILL", "tool.illegal_instruction"),
}

_KILLED_RE = re.compile(r"\bexited with code -9(?!\d)")


def confirmed_fatal_signal(
    message: str,
    *,
    raw_returncode: int | None = None,
) -> tuple[int, str, str] | None:
    """Return (signal_number, signal_name, canonical_code) ONLY from independent wait-status
    (P0-14).

    Arbitrary log/message text (such as `hello exited with code -4` or `signal=SIGILL`)
    WITHOUT an authoritative negative wait-status `raw_returncode` can NEVER confirm a native crash!
    """
    _ = message
    if isinstance(raw_returncode, int) and not isinstance(raw_returncode, bool):
        return _FATAL_SIGNAL_BY_CODE.get(raw_returncode)
    return None


def was_killed(message: str, *, raw_returncode: int | None = None) -> bool:
    """Whether independent wait-status confirmed that the process was killed by SIGKILL (-9)
    (P0-14).
    """
    _ = message
    if isinstance(raw_returncode, int) and not isinstance(raw_returncode, bool):
        return raw_returncode == -9
    return False


def _tail(lines: list[str]) -> list[tuple[int, str]]:
    """The last non-empty lines of the log, numbered."""
    numbered = [(line_no, text) for line_no, text in enumerate(lines, start=1) if text.strip()]
    return numbered[-MAX_TAIL_LINES:]


def _first_and_last_distinct(lines: list[LeveledLine], limit: int) -> list[LeveledLine]:
    """The first line and the last *limit* - 1 others with distinct texts, in log order."""
    first = lines[0]
    others = [line for line in lines[1:] if line.text != first.text]
    return [first, *_last_distinct(others, limit - 1, key=lambda line: line.text)]


def _tail_level(text: str) -> str:
    level = line_level(text)
    return level.value if level is not None else "context"


def _last_distinct(lines: list[LeveledLine], limit: int, *, key) -> list[LeveledLine]:
    """The last *limit* lines with distinct keys, in log order."""
    kept: dict[str, LeveledLine] = {}
    for line in reversed(lines):
        if len(kept) == limit:
            break
        kept.setdefault(key(line), line)
    return sorted(kept.values())


def _evidence(line_no: int, level: str, text: str) -> FailureEvidence:
    return {"line": line_no, "level": level, "text": _clip(strip_ansi(text).strip())}


def _clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT_LENGTH else text[: MAX_TEXT_LENGTH - 3] + "..."


def _relative(path: Path, workspace_dir: Path) -> str:
    try:
        return path.resolve().relative_to(workspace_dir.resolve()).as_posix()
    except ValueError:
        return str(path)
