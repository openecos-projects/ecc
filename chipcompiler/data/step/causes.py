"""Recognized causes of a step failure: a stable code, the kind, and a hint.

A step that fails for a reason ECC recognizes gets ``code`` and ``hint`` in
its failure record (``chipcompiler.data.step.failure``), and the kind of the
cause replaces the kind ECC observed: a crash caused by a clock name that the
design does not have is an ``input_error``. An unrecognized failure keeps its
observed kind and has no code. The codes:

* ``synthesis.top_not_found``: ``design.top`` names no module of the RTL;
* ``synthesis.module_not_found``: the RTL instantiates a module that no RTL
  source of the design defines;
* ``synthesis.rtl_error``: the RTL does not parse or elaborate (Yosys reports
  ``<file>:<line>: ERROR: ...``);
* ``timing.port_not_found``: the timing constraints name a port the design
  does not have, such as a misspelled clock (the synthesis clock check, or an
  STA error; an STA warning before a crash makes it a likely cause);
* ``step.input_missing``: no earlier step produces an input of the step and
  the project does not declare it;
* ``tool.not_found``: the step's tool is not installed or not found;
* ``resource.out_of_memory``: the step ran out of memory and its tool said so
  (``std::bad_alloc``, ``MemoryError``, ...);
* ``step.killed``: the step's process was killed with SIGKILL and nothing says
  why: the system's out-of-memory killer most often, or a person or another
  program. The code says what ECC observed; the hint names the likely cause.

The rules read only the step log and ECC's failure message, so they apply to
whichever step the failure happened in. They read the errors the log ends with:
an error or a warning the tool went on after is not why it stopped. A *likely*
cause keeps the kind ECC observed (``Cause.kind`` is None) and its hint says so.
"""

import difflib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from chipcompiler.data.step.failure import FailureKind, was_killed
from chipcompiler.diagnostics.model import RemediationAction, StructuredStepError, make_action
from chipcompiler.diagnostics.pressure import classify_kill_oom
from chipcompiler.utility.tool_log import LeveledLine, LineLevel, log_errors

#: Design inputs are copied into a workspace when it is created; a fix in the
#: project reaches an existing workspace when ``ecc workspace refresh`` rebuilds it.
_APPLY_FIX = (
    "an existing workspace keeps the design inputs it was created with: apply the fix "
    "with ecc workspace refresh <workspace>, then run it again"
)


@dataclass(frozen=True)
class Cause:
    code: str
    #: The kind of the cause; None when it is only likely.
    kind: FailureKind | None
    hint: str
    facts: dict[str, object] = field(default_factory=dict)
    actions: list[RemediationAction] = field(default_factory=list)
    confidence: str = "confirmed"


class _Evidence(NamedTuple):
    message: str
    lines: list[str]
    leveled: list[LeveledLine]
    #: The errors and crash lines the log ends with.
    closing: list[LeveledLine]

    def errors(self) -> list[str]:
        return [line.text for line in self.closing]

    def only_crashed(self) -> bool:
        return bool(self.closing) and all(line.level is LineLevel.CRASH for line in self.closing)

    def warnings(self) -> list[str]:
        return [line.text for line in self.leveled if line.level is LineLevel.WARNING]


def recognize_cause(
    message: str,
    lines: list[str],
    leveled: list[LeveledLine],
    *,
    step_name: str | None = None,
    workspace_dir: Path | None = None,
    step_dir: Path | None = None,
    started_at: float = 0,
    no_clock: bool = False,
    resource_observation: Mapping[str, object] | None = None,
) -> Cause | None:
    """The first recognized cause of a failure, from its message and step log."""
    closing = log_errors(leveled, len(lines)).closing
    evidence = _Evidence(message, lines, leveled, closing)
    from chipcompiler.data.step.failure import confirmed_fatal_signal

    raw_rc: int | None = None
    if isinstance(resource_observation, Mapping):
        cand_rc = resource_observation.get("raw_returncode")
        if isinstance(cand_rc, int) and not isinstance(cand_rc, bool):
            raw_rc = cand_rc

    arb = (
        resource_observation.get("arbitration")
        if isinstance(resource_observation, Mapping)
        else None
    )
    arb_primary_code = (
        arb.get("primary_code")
        if isinstance(arb, Mapping) and isinstance(arb.get("primary_code"), str)
        else None
    )
    arb_conf = str(arb.get("confidence") or "") if isinstance(arb, Mapping) else ""

    # ADR-D5 Level 2 Priority 10: Confirmed independent kernel/cgroup OOM kill ALWAYS outranks
    # native signal heuristics and generic kill/error codes (F12).
    oom_code, oom_conf, _ = classify_kill_oom(resource_observation)
    if (oom_code == "resource.oom_killed" and oom_conf == "confirmed") or (
        arb_primary_code == "resource.oom_killed" and arb_conf == "confirmed"
    ):
        return _killed(resource_observation, force_confirmed_oom=True)

    # ADR-D5 Level 2 Priority 20: Confirmed independent native fatal signal.
    if fatal := confirmed_fatal_signal(message, raw_returncode=raw_rc):
        sig_num, sig_name, code = fatal
        facts: dict[str, object] = {"signal_number": sig_num, "signal_name": sig_name}
        if oom_hint := _out_of_memory(evidence):
            facts["secondary_memory_hint"] = oom_hint.facts.get("memory_error", "memory_error")
        return Cause(
            code,
            FailureKind.TOOL_CRASH,
            f"Underlying EDA tool crashed with {sig_name} (not a user operation error).",
            facts,
            [],
            "confirmed",
        )
    # R6-11: Honor authoritative D5 arbitration outcome (confirmed timeouts, protocol/contract
    # violations, and plugin domain codes) BEFORE falling back to generic signal-kill or log
    # regexes!
    if isinstance(arb, Mapping):
        arb_code = arb_primary_code
        effective_arb_conf = str(arb.get("confidence") or "confirmed")
        if isinstance(arb_code, str) and arb_code:
            if arb_code in {
                "resource.step_timeout",
                "resource.job_timeout",
                "resource.wall_timeout",
                "resource.startup_timeout",
            }:
                timeout_facts: dict[str, object] = {}
                if arb.get("effective_stop_event_id"):
                    timeout_facts["effective_stop_event_id"] = arb["effective_stop_event_id"]
                return Cause(
                    arb_code,
                    FailureKind.TOOL_ERROR,
                    "Step execution exceeded its configured timeout limit.",
                    timeout_facts,
                    [],
                    effective_arb_conf,
                )
            if arb_code in {"tool.protocol_violation", "diagnostic.contract_invalid"}:
                return Cause(
                    arb_code,
                    FailureKind.TOOL_ERROR,
                    f"Tool structured result failed contract verification ({arb_code}).",
                    {},
                    [],
                    effective_arb_conf,
                )
            if effective_arb_conf == "confirmed" and arb_code not in {
                "tool.unclassified_failure",
                "step.killed",
                "resource.oom_killed",
                "resource.out_of_memory",
            }:
                return Cause(
                    arb_code,
                    FailureKind.TOOL_ERROR,
                    message,
                    {},
                    [],
                    effective_arb_conf,
                )
    if was_killed(message, raw_returncode=raw_rc):
        return _killed(resource_observation)
    if step_name:
        if infrastructure := _tool_not_found(evidence) or _out_of_memory(evidence):
            return infrastructure
        from chipcompiler.diagnostics.rules.registry import StepDiagnosticContext, recognize

        context = StepDiagnosticContext(
            step_name,
            message,
            lines,
            leveled,
            closing,
            workspace_dir,
            step_dir,
            resource_observation=resource_observation,
            no_clock=no_clock,
        )
        context.load_reports(started_at)
        if cause := recognize(context):
            return cause
    for rule in _RULES:
        cause = rule(evidence)
        if cause is not None:
            if step_name and cause.code.startswith(("synthesis.", "timing.")):
                for action in cause.actions:
                    action.setdefault("rerun_from_step", step_name)
                    action.setdefault("ui_target", "step_config")
                    action.setdefault("cli_command", f"ecc run --only {step_name}")
            return cause
    if isinstance(arb, Mapping):
        arb_code = arb.get("primary_code")
        if (
            isinstance(arb_code, str)
            and arb_code
            and arb_code not in {"tool.unclassified_failure", "step.killed"}
        ):
            return Cause(
                arb_code,
                FailureKind.TOOL_ERROR,
                message,
                {},
                [],
                str(arb.get("confidence") or "confirmed"),
            )
    return None


_MAX_MODULES = 5
_TOP_NOT_FOUND = re.compile(r"ERROR: Module `\\?([^']+)' not found!")
_RTLIL_MODULE = re.compile(r"Generating RTLIL representation for module `\\?([^']+)'")


def _top_not_found(evidence: _Evidence) -> Cause | None:
    match = next(filter(None, map(_TOP_NOT_FOUND.search, evidence.errors())), None)
    if match is None:
        return None
    top = match.group(1)
    modules = list(dict.fromkeys(_RTLIL_MODULE.findall("\n".join(evidence.lines))))
    closest = difflib.get_close_matches(top, modules, n=1)
    if closest:
        guess = f"; did you mean `{closest[0]}`?"
    elif modules:
        more = ", ..." if len(modules) > _MAX_MODULES else ""
        guess = f"; it defines {', '.join(modules[:_MAX_MODULES])}{more}."
    else:
        guess = "."
    suggested_top = closest[0] if closest else (modules[0] if len(modules) == 1 else "<module>")
    return Cause(
        "synthesis.top_not_found",
        FailureKind.INPUT_ERROR,
        f"design.top is `{top}`, but the RTL defines no module of that name{guess} "
        f"Set it with ecc project set design.top <module>; {_APPLY_FIX}.",
        {"top": top, "candidates": closest or modules[:_MAX_MODULES]},
        [
            make_action(
                "set_design_top",
                "Set the design top module",
                ui_target="open_config",
                cli_command=f"ecc project set design.top {suggested_top}",
            )
        ],
    )


_MODULE_NOT_FOUND = re.compile(
    r"ERROR: Module `\\?([^']+)' referenced in module `\\?([^']+)' in cell `\\?([^']+)' "
    r"is not part of the design"
)


def _module_not_found(evidence: _Evidence) -> Cause | None:
    match = next(filter(None, map(_MODULE_NOT_FOUND.search, evidence.errors())), None)
    if match is None:
        return None
    missing, parent, cell = match.groups()
    modules = dict.fromkeys(_RTLIL_MODULE.findall("\n".join(evidence.lines)))
    closest = difflib.get_close_matches(missing, [name for name in modules if name != missing], n=1)
    guess = f" (did you mean `{closest[0]}`?)" if closest else ""
    return Cause(
        "synthesis.module_not_found",
        FailureKind.INPUT_ERROR,
        f"Module `{parent}` instantiates `{missing}` (cell `{cell}`), which no RTL source of "
        f"the design defines{guess}. Add the file that defines it with ecc project add "
        f"design.rtl <file>, or correct the name; {_APPLY_FIX}.",
        {"missing_module": missing, "parent_module": parent, "cell": cell},
        [
            make_action(
                "add_rtl",
                "Add the missing RTL source",
                ui_target="open_config",
                cli_command="ecc project add design.rtl <file>",
            )
        ],
    )


_RTL_ERROR = re.compile(r"^(?P<file>\S+?):(?P<line>\d+)(?::\d+)?: ERROR: (?P<what>.+)$")


def _rtl_error(evidence: _Evidence) -> Cause | None:
    match = next(filter(None, map(_RTL_ERROR.match, evidence.errors())), None)
    if match is None:
        return None
    location: dict[str, object] = {"file": match["file"], "line": int(match["line"])}
    where = f"{match.group('file').rsplit('/', 1)[-1]}:{match.group('line')}"
    return Cause(
        "synthesis.rtl_error",
        FailureKind.INPUT_ERROR,
        f"The RTL has an error at {where}: {match.group('what').rstrip('.')}. "
        f"Fix the source file; {_APPLY_FIX}.",
        location,
        [make_action("open_source", "Open RTL source", params=location)],
    )


_PORT_NOT_FOUND = re.compile(
    # OpenSTA reading the constraints, or the synthesis check of the clock targets.
    r"^\[(?:WARNING|ERROR) STA-\d+\] port '([^']+)' not found"
    r"|clock target '([^']+)' of the timing constraints is not a port"
)


def _port_hint(port: str) -> str:
    return (
        f"The timing constraints name port `{port}`, which the design does not have. "
        "Check the ports that create_clock and the other commands of the timing "
        "file (design.sdc) name; without a timing file, design.clock_port names the clock; "
        f"{_APPLY_FIX}."
    )


def _port_in(lines: list[str]) -> str | None:
    match = next(filter(None, map(_PORT_NOT_FOUND.search, lines)), None)
    return (match.group(1) or match.group(2)) if match is not None else None


def _port_not_found(evidence: _Evidence) -> Cause | None:
    port = _port_in(evidence.errors())
    if port is None:
        return None
    return Cause(
        "timing.port_not_found",
        FailureKind.INPUT_ERROR,
        _port_hint(port),
        {"port": port},
        [
            make_action(
                "edit_timing_constraints",
                "Edit timing constraints",
                ui_target="open_config",
                cli_command="ecc project show",
            )
        ],
    )


def _port_warning_before_crash(evidence: _Evidence) -> Cause | None:
    # Many runs with this warning succeed; only a crash without another error
    # makes it worth naming, and then only as a likely cause.
    if not evidence.only_crashed():
        return None
    port = _port_in(evidence.warnings())
    if port is None:
        return None
    return Cause(
        "timing.port_not_found",
        None,
        f"Likely cause, not certain: {_port_hint(port)}",
        {"port": port},
        [
            make_action(
                "edit_timing_constraints",
                "Edit timing constraints",
                ui_target="open_config",
                cli_command="ecc project show",
            )
        ],
        "likely",
    )


_INPUT_MISSING = re.compile(r"cannot run: missing ([^(]+?) \(")


def _input_missing(evidence: _Evidence) -> Cause | None:
    match = _INPUT_MISSING.search(evidence.message)
    if match is None:
        return None
    error = missing_input_error(match.group(1), evidence.message)
    return Cause(
        error.code, FailureKind.INPUT_ERROR, error.hint, error.facts or {}, error.actions or []
    )


def missing_input_error(missing: str, message: str) -> StructuredStepError:
    return StructuredStepError(
        code="step.input_missing",
        message=message,
        substage="input_validation",
        hint=f"No earlier step of the flow produces {missing}, and the project does not "
        "declare it. Declare it in [design] of ecc.toml, or run a range that starts at a "
        "step that produces it.",
        facts={"missing_input": missing},
        actions=[
            make_action("inspect_inputs", "Inspect design inputs", cli_command="ecc project show")
        ],
    )


def _tool_not_found(evidence: _Evidence) -> Cause | None:
    if "executable not found" not in evidence.message:
        return None
    return Cause(
        "tool.not_found",
        FailureKind.MISSING_TOOL,
        "The step's tool is not installed or not found. ecc doctor shows what is missing "
        "and how to point ECC at it.",
        {"error": "executable not found"},
        [make_action("run_doctor", "Check tool availability", cli_command="ecc doctor")],
    )


_OUT_OF_MEMORY = re.compile(
    r"std::bad_alloc|\bMemoryError\b|Cannot allocate memory|out of memory", re.IGNORECASE
)


_FREE_MEMORY = "free memory, or run fewer steps at once ([flow] max_parallel_steps in ecc.toml)"


def _out_of_memory(evidence: _Evidence) -> Cause | None:
    """Detect in-process memory allocation failure messages without misclassifying them as kernel
    OOM kills (P1-13).

    `resource.oom_killed` is reserved strictly for authoritative kernel/cgroup/Docker OOM evidence
    (handled by `_killed`). Plain log text like `std::bad_alloc` or `MemoryError` maps to
    `tool.unclassified_failure` with FailureKind.TOOL_ERROR.
    """
    last_line = next((line for line in reversed(evidence.lines) if line.strip()), "")
    match = next(
        filter(None, map(_OUT_OF_MEMORY.search, [evidence.message, *evidence.errors(), last_line])),
        None,
    )
    if match is None:
        return None
    return Cause(
        "tool.unclassified_failure",
        FailureKind.TOOL_ERROR,
        f"The step reported a memory allocation failure: {_FREE_MEMORY}.",
        {"memory_error": match.group(), "allocation_failure": True},
        _memory_actions(),
        "likely",
    )


def _memory_actions() -> list[RemediationAction]:
    return [
        make_action("reduce_parallelism", "Reduce the number of parallel steps"),
        make_action("resume", "Resume the flow", cli_command="ecc run --resume"),
    ]


def _killed(
    observation: Mapping[str, object] | None,
    *,
    force_confirmed_oom: bool = False,
) -> Cause:
    code, confidence, facts = classify_kill_oom(observation)
    if code == "resource.oom_killed" or force_confirmed_oom:
        return Cause(
            "resource.oom_killed",
            FailureKind.TOOL_CRASH,
            f"The cgroup recorded an OOM kill: {_FREE_MEMORY}.",
            facts,
            _memory_actions(),
            "confirmed" if force_confirmed_oom else confidence,
        )
    return Cause(
        "step.killed",
        FailureKind.TOOL_CRASH,
        "The step's process was killed (SIGKILL) and nothing says why. Most often the "
        f"system's out-of-memory killer does this: then {_FREE_MEMORY}. A person or "
        "another program can also have killed it (kill -9, a job time limit, a container "
        "memory limit): then run the step again.",
        facts,
        _memory_actions(),
        confidence,
    )


#: In order: certain causes first.
_RULES: tuple[Callable[[_Evidence], Cause | None], ...] = (
    _top_not_found,
    _module_not_found,
    _rtl_error,
    _port_not_found,
    _input_missing,
    _tool_not_found,
    _out_of_memory,
    _port_warning_before_crash,
)
