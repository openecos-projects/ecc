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
from collections.abc import Callable
from typing import NamedTuple

from chipcompiler.data.step.failure import FailureKind, was_killed
from chipcompiler.utility.tool_log import LeveledLine, LineLevel, log_errors

#: Design inputs are copied into a workspace when it is created; a fix in the
#: project reaches an existing workspace when ``ecc workspace refresh`` rebuilds it.
_APPLY_FIX = (
    "an existing workspace keeps the design inputs it was created with: apply the fix "
    "with ecc workspace refresh <workspace>, then run it again"
)


class Cause(NamedTuple):
    code: str
    #: The kind of the cause; None when it is only likely.
    kind: FailureKind | None
    hint: str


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


def recognize_cause(message: str, lines: list[str], leveled: list[LeveledLine]) -> Cause | None:
    """The first recognized cause of a failure, from its message and step log."""
    closing = log_errors(leveled, len(lines)).closing
    evidence = _Evidence(message, lines, leveled, closing)
    for rule in _RULES:
        cause = rule(evidence)
        if cause is not None:
            return cause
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
    return Cause(
        "synthesis.top_not_found",
        FailureKind.INPUT_ERROR,
        f"design.top is `{top}`, but the RTL defines no module of that name{guess} "
        f"Set it with ecc project set design.top <module>; {_APPLY_FIX}.",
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
    )


_RTL_ERROR = re.compile(r"^(?P<file>\S+?):(?P<line>\d+)(?::\d+)?: ERROR: (?P<what>.+)$")


def _rtl_error(evidence: _Evidence) -> Cause | None:
    match = next(filter(None, map(_RTL_ERROR.match, evidence.errors())), None)
    if match is None:
        return None
    where = f"{match.group('file').rsplit('/', 1)[-1]}:{match.group('line')}"
    return Cause(
        "synthesis.rtl_error",
        FailureKind.INPUT_ERROR,
        f"The RTL has an error at {where}: {match.group('what').rstrip('.')}. "
        f"Fix the source file; {_APPLY_FIX}.",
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
    return Cause("timing.port_not_found", FailureKind.INPUT_ERROR, _port_hint(port))


def _port_warning_before_crash(evidence: _Evidence) -> Cause | None:
    # Many runs with this warning succeed; only a crash without another error
    # makes it worth naming, and then only as a likely cause.
    if not evidence.only_crashed():
        return None
    port = _port_in(evidence.warnings())
    if port is None:
        return None
    return Cause("timing.port_not_found", None, f"Likely cause, not certain: {_port_hint(port)}")


_INPUT_MISSING = re.compile(r"cannot run: missing ([^(]+?) \(")


def _input_missing(evidence: _Evidence) -> Cause | None:
    match = _INPUT_MISSING.search(evidence.message)
    if match is None:
        return None
    return Cause(
        "step.input_missing",
        FailureKind.INPUT_ERROR,
        f"No earlier step of the flow produces {match.group(1)}, and the project does not "
        "declare it. Declare it in [design] of ecc.toml, or run a range that starts at a "
        "step that produces it.",
    )


def _tool_not_found(evidence: _Evidence) -> Cause | None:
    if "executable not found" not in evidence.message:
        return None
    return Cause(
        "tool.not_found",
        FailureKind.MISSING_TOOL,
        "The step's tool is not installed or not found. ecc doctor shows what is missing "
        "and how to point ECC at it.",
    )


_OUT_OF_MEMORY = re.compile(
    r"std::bad_alloc|\bMemoryError\b|Cannot allocate memory|out of memory", re.IGNORECASE
)


_FREE_MEMORY = "free memory, or run fewer steps at once ([flow] max_parallel_steps in ecc.toml)"


def _out_of_memory(evidence: _Evidence) -> Cause | None:
    if not any(map(_OUT_OF_MEMORY.search, [evidence.message, *evidence.errors()])):
        return None
    return Cause(
        "resource.out_of_memory",
        FailureKind.TOOL_CRASH,
        f"The step ran out of memory: {_FREE_MEMORY}.",
    )


def _killed(evidence: _Evidence) -> Cause | None:
    # Nothing in the log or the exit code says who sent the signal, so the code
    # names what ECC observed and the hint the causes worth checking.
    if not was_killed(evidence.message):
        return None
    return Cause(
        "step.killed",
        FailureKind.TOOL_CRASH,
        "The step's process was killed (SIGKILL) and nothing says why. Most often the "
        f"system's out-of-memory killer does this: then {_FREE_MEMORY}. A person or "
        "another program can also have killed it (kill -9, a job time limit, a container "
        "memory limit): then run the step again.",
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
    _killed,
    _port_warning_before_crash,
)
