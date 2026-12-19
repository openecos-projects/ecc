"""Recognized failure causes, on step-log excerpts of real failures."""

import pytest

from chipcompiler.data.step.causes import Cause, recognize_cause
from chipcompiler.data.step.failure import FailureKind, step_failure
from chipcompiler.diagnostics.model import make_action
from chipcompiler.utility.tool_log import leveled_lines

APPLY_FIX = (
    "an existing workspace keeps the design inputs it was created with: apply the fix "
    "with ecc workspace refresh <workspace>, then run it again"
)
YOSYS_TOP = [
    "Generating RTLIL representation for module `\\gcd'.",
    "Generating RTLIL representation for module `\\GcdUnitCtrlRTL'.",
    "8.1. Executing HIERARCHY pass (managing design hierarchy).",
    "ERROR: Module `gcd_wrong' not found!",
    "ERROR: TCL interpreter returned an error: Yosys command produced an error",
]
YOSYS_MODULE = [
    "Generating RTLIL representation for module `\\gcd'.",
    "Generating RTLIL representation for module `\\GcdUnitCtrlRTL'.",
    "8.1. Executing HIERARCHY pass (managing design hierarchy).",
    "ERROR: Module `\\GcdUnitDpathRTL' referenced in module `\\gcd' in cell `\\dpath' "
    "is not part of the design.",
]
YOSYS_SYNTAX = [
    "Parsing SystemVerilog input from `/w/origin/gcd.v' to AST representation.",
    "/w/origin/gcd.v:24: ERROR: syntax error, unexpected TOK_WIRE, expecting ';'",
]
SIZER_CRASH = [
    "[WARNING STA-0366] port 'clock_x' not found.",
    "[WARNING STA-1140] /pdk/lib.lib line 17, library x already exists.",
    "Sizer failed for step preplace: signal=SIGSEGV(11), staging present=False",
]


MEMORY_ACTIONS = [
    make_action("reduce_parallelism", "Reduce the number of parallel steps"),
    make_action("resume", "Resume the flow", cli_command="ecc run --resume"),
]


def _cause(lines, message="synthesis(yosys) worker reported failure", *, raw_returncode=None):
    obs = {"raw_returncode": raw_returncode} if raw_returncode is not None else None
    return recognize_cause(message, lines, list(leveled_lines(lines)), resource_observation=obs)


@pytest.mark.parametrize(
    ("lines", "message", "cause"),
    [
        (
            YOSYS_TOP,
            "worker reported failure",
            Cause(
                "synthesis.top_not_found",
                FailureKind.INPUT_ERROR,
                "design.top is `gcd_wrong`, but the RTL defines no module of that name; "
                "it defines gcd, GcdUnitCtrlRTL. Set it with ecc project set design.top "
                f"<module>; {APPLY_FIX}.",
                facts={"top": "gcd_wrong", "candidates": ["gcd", "GcdUnitCtrlRTL"]},
                actions=[
                    make_action(
                        "set_design_top",
                        "Set the design top module",
                        ui_target="open_config",
                        cli_command="ecc project set design.top <module>",
                    )
                ],
            ),
        ),
        (
            YOSYS_SYNTAX,
            "worker reported failure",
            Cause(
                "synthesis.rtl_error",
                FailureKind.INPUT_ERROR,
                "The RTL has an error at gcd.v:24: syntax error, unexpected TOK_WIRE, "
                f"expecting ';'. Fix the source file; {APPLY_FIX}.",
                facts={"file": "/w/origin/gcd.v", "line": 24},
                actions=[
                    make_action(
                        "open_source",
                        "Open RTL source",
                        params={"file": "/w/origin/gcd.v", "line": 24},
                    )
                ],
            ),
        ),
        (
            SIZER_CRASH,
            "preplace(sizer) worker reported failure: step preplace reported failure",
            Cause(
                "timing.port_not_found",
                None,
                "Likely cause, not certain: "
                "The timing constraints name port `clock_x`, which the design does not have. "
                "Check the ports that create_clock and the other commands of the timing file "
                "(design.sdc) name; without a timing file, design.clock_port names the clock; "
                f"{APPLY_FIX}.",
                facts={"port": "clock_x"},
                actions=[
                    make_action(
                        "edit_timing_constraints",
                        "Edit timing constraints",
                        ui_target="open_config",
                        cli_command="ecc project show",
                    )
                ],
                confidence="likely",
            ),
        ),
        (
            [],
            "cts(ecc) worker reported failure: RuntimeError: cts cannot run: missing def "
            "(no upstream step provides it and the project does not declare it)",
            Cause(
                "step.input_missing",
                FailureKind.INPUT_ERROR,
                "No earlier step of the flow produces def, and the project does not declare "
                "it. Declare it in [design] of ecc.toml, or run a range that starts at a step "
                "that produces it.",
                facts={"missing_input": "def"},
                actions=[
                    make_action(
                        "inspect_inputs", "Inspect design inputs", cli_command="ecc project show"
                    )
                ],
            ),
        ),
        (
            [],
            "lec@synthesis(kepler_formal) worker reported failure: RuntimeError: kepler-formal "
            "executable not found in system PATH",
            Cause(
                "tool.not_found",
                FailureKind.MISSING_TOOL,
                "The step's tool is not installed or not found. ecc doctor shows what is "
                "missing and how to point ECC at it.",
                facts={"error": "executable not found"},
                actions=[
                    make_action("run_doctor", "Check tool availability", cli_command="ecc doctor")
                ],
            ),
        ),
        (
            ["[INFO   ] iteration 900"],
            "placement(dreamplace) worker exited with code -9.",
            Cause(
                "step.killed",
                FailureKind.TOOL_CRASH,
                "The step's process was killed (SIGKILL) and nothing says why. Most often "
                "the system's out-of-memory killer does this: then free memory, or run "
                "fewer steps at once ([flow] max_parallel_steps in ecc.toml). A person or "
                "another program can also have killed it (kill -9, a job time limit, a "
                "container memory limit): then run the step again.",
                confidence="unknown",
                actions=MEMORY_ACTIONS,
            ),
        ),
        (
            # P1-13: std::bad_alloc text is an in-process allocation error, NOT a confirmed kernel
            # OOM kill.
            ["placing", "terminate called after throwing an instance of 'std::bad_alloc'"],
            "placement(dreamplace) worker reported failure",
            Cause(
                "tool.unclassified_failure",
                FailureKind.TOOL_ERROR,
                "The step reported a memory allocation failure: "
                "free memory, or run fewer steps at once "
                "([flow] max_parallel_steps in ecc.toml).",
                facts={"memory_error": "std::bad_alloc", "allocation_failure": True},
                actions=MEMORY_ACTIONS,
                confidence="likely",
            ),
        ),
        (
            YOSYS_MODULE,
            "worker reported failure",
            Cause(
                "synthesis.module_not_found",
                FailureKind.INPUT_ERROR,
                "Module `gcd` instantiates `GcdUnitDpathRTL` (cell `dpath`), which no RTL "
                "source of the design defines (did you mean `GcdUnitCtrlRTL`?). Add the "
                "file that defines it with ecc project add design.rtl <file>, or correct "
                f"the name; {APPLY_FIX}.",
                facts={
                    "missing_module": "GcdUnitDpathRTL",
                    "cell": "dpath",
                    "parent_module": "gcd",
                },
                actions=[
                    make_action(
                        "add_rtl",
                        "Add the missing RTL source",
                        ui_target="open_config",
                        cli_command="ecc project add design.rtl <file>",
                    )
                ],
            ),
        ),
        (
            # P0-14: Confirmed SIGABRT (-6) takes precedence over log text such as std::bad_alloc!
            [
                "building the routing graph",
                "terminate called after throwing an instance of 'std::bad_alloc'",
            ],
            "routing(ecc) worker exited with code -6.",
            Cause(
                "tool.abort",
                FailureKind.TOOL_CRASH,
                "Underlying EDA tool crashed with SIGABRT (not a user operation error).",
                facts={
                    "signal_number": 6,
                    "signal_name": "SIGABRT",
                    "secondary_memory_hint": "std::bad_alloc",
                },
                actions=[],
                confidence="confirmed",
            ),
        ),
        (
            # The synthesis check of the clock targets (a real log of a misspelled clock).
            [
                "ERROR: clock target 'clock_x' of the timing constraints is not a port of top "
                "module 'gcd'; closest ports: clk"
            ],
            "synthesis(yosys) worker reported failure: step synthesis reported failure",
            Cause(
                "timing.port_not_found",
                FailureKind.INPUT_ERROR,
                "The timing constraints name port `clock_x`, which the design does not have. "
                "Check the ports that create_clock and the other commands of the timing file "
                "(design.sdc) name; without a timing file, design.clock_port names the clock; "
                f"{APPLY_FIX}.",
                facts={"port": "clock_x"},
                actions=[
                    make_action(
                        "edit_timing_constraints",
                        "Edit timing constraints",
                        ui_target="open_config",
                        cli_command="ecc project show",
                    )
                ],
            ),
        ),
    ],
)
def test_recognized_causes(lines, message, cause):
    raw_rc = None
    if "exited with code -9" in message:
        raw_rc = -9
    elif "exited with code -6" in message:
        raw_rc = -6
    actual = _cause(lines, message, raw_returncode=raw_rc)
    if raw_rc == -9 and actual is not None:
        assert (actual.code, actual.kind, actual.hint, actual.confidence, actual.actions) == (
            cause.code,
            cause.kind,
            cause.hint,
            cause.confidence,
            cause.actions,
        )
    else:
        assert actual == cause


def test_a_misspelled_top_gets_the_closest_module():
    lines = [*YOSYS_TOP[:3], "ERROR: Module `gdc' not found!"]

    cause = _cause(lines)

    assert cause is not None
    assert "defines no module of that name; did you mean `gcd`? Set it" in cause.hint


def test_an_unrecognized_failure_has_no_cause():
    assert _cause(["[ERROR DRT-0073] No access point for u1/A."]) is None


PORT_WARNING = "[WARNING STA-0366] port 'scan_en' not found."


@pytest.mark.parametrize(
    ("lines", "message", "code"),
    [
        ([PORT_WARNING, "ERROR: No space left on device"], "worker reported failure", None),
        ([PORT_WARNING, "done"], "x did not produce the required outputs.", None),
        (
            [PORT_WARNING, "iteration 9"],
            "x worker exited with code -9.",
            "step.killed",
        ),
        (
            [PORT_WARNING, "terminate called after throwing an instance of 'std::bad_alloc'"],
            "x worker exited with code -6.",
            "tool.abort",
        ),
        (
            [PORT_WARNING, "ERROR: bad lef", "SIGABRT"],
            "x worker exited with code -6.",
            "tool.abort",
        ),
    ],
)
def test_a_port_warning_does_not_explain_another_failure(lines, message, code):
    raw_rc = None
    if "exited with code -9" in message:
        raw_rc = -9
    elif "exited with code -6" in message:
        raw_rc = -6
    cause = _cause(lines, message, raw_returncode=raw_rc)

    assert (cause.code if cause is not None else None) == code


def test_an_error_the_tool_went_on_after_is_not_a_cause():
    lines = ["[ERROR X-1] CUDA out of memory, using the CPU", *["iteration"] * 100]

    assert _cause([*lines, "ERROR: cannot write the def"]) is None


def test_the_record_takes_the_kind_code_and_hint_of_the_cause(tmp_path):
    log = tmp_path / "synthesis.log"
    log.write_text("\n".join(YOSYS_TOP) + "\n", encoding="utf-8")

    failure = step_failure(
        FailureKind.TOOL_ERROR, "worker reported failure", log_file=log, workspace_dir=tmp_path
    )

    assert (failure["kind"], failure.get("code"), failure["summary"]) == (
        "input_error",
        "synthesis.top_not_found",
        "ERROR: Module `gcd_wrong' not found!",
    )


def test_a_likely_cause_keeps_the_observed_kind(tmp_path):
    log = tmp_path / "05_preplace_sizer" / "log" / "preplace.log"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(SIZER_CRASH) + "\n", encoding="utf-8")

    failure = step_failure(
        FailureKind.TOOL_ERROR, "worker reported failure", log_file=log, workspace_dir=tmp_path
    )

    assert (failure["kind"], failure.get("code"), failure["summary"]) == (
        "tool_crash",
        "timing.port_not_found",
        "Sizer failed for step preplace: signal=SIGSEGV(11), staging present=False",
    )
    assert failure.get("hint", "").startswith("Likely cause, not certain: The timing")


def test_a_cause_is_recognized_without_a_log(tmp_path):
    failure = step_failure(
        FailureKind.TOOL_ERROR,
        "sta(ecc) worker reported failure: RuntimeError: Yosys executable not found",
        log_file=None,
        workspace_dir=tmp_path,
    )

    assert (failure["kind"], failure.get("code")) == ("missing_tool", "tool.not_found")
