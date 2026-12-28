"""The golden matrix: fixture constraints and their hand-written expectations.

Every expectation here is authored by hand and must be reviewed by a second
person (plan §4.3). Nothing is generated from iSTA: an oracle derived from the
tool under test can only prove that iSTA agrees with itself (plan §1).

Each case is a small SDC script plus the expectations that state, per command,
what iSTA must have done and what the retained model must show. Line numbers pin
an expectation to exactly one executed command - fixtures repeat command names on
purpose (plan F5 has two ``set_load`` calls).

``defects`` names the expectations this harness has **proven** iSTA does not
currently meet. They stay in the matrix as required truth and are asserted to
still fail, so a fix shows up as a test failure asking for the marker to be
removed, and a silent regression cannot hide behind a softened oracle.
"""

from dataclasses import dataclass, field

from chipcompiler.data.timing.oracle import (
    LOST,
    PRESERVED,
    UNSUPPORTED,
    Expectation,
    Fact,
    Oracle,
    matching,
)
from chipcompiler.data.timing.trace import NO_HANDLER, REJECTED

#: The register pin of a real flop in the GCD fixture netlist. A generated clock
#: needs a real target pin to be retained at all.
FLOP_CK = "{ctrl.curr_state__0_0__reg_p/CK}"


@dataclass(frozen=True)
class Case:
    """One golden fixture: its constraints and what they must mean."""

    name: str
    sdc: str
    oracle: Oracle
    #: Expectation id -> the verdict the harness actually computes today, for
    #: expectations this work has **proven** iSTA does not meet. They stay in the
    #: matrix as required truth and are asserted to still fail, so a fix shows up
    #: as a test failure asking for the marker to be removed, and a regression
    #: cannot hide behind a softened oracle.
    defects: dict[str, str] = field(default_factory=dict)


def _clock(name: str, line: int, period: float) -> Expectation:
    return Expectation(
        id=f"{name}-clock",
        line=line,
        command="create_clock",
        verdict=PRESERVED,
        facts=(
            Fact(("clocks", name, "period"), period),
            Fact(("clocks", name, "is_generated"), value=False),
        ),
    )


MULTIPLE_CLOCKS = Case(
    name="G1",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
create_clock -name ref_clk -period 40 [get_ports req_val]
""",
    oracle=Oracle(
        fixture="G1",
        expectations=(
            _clock("clk", 1, 20.0),
            _clock("ref_clk", 2, 40.0),
        ),
    ),
)


GENERATED_CLOCK = Case(
    name="G2",
    sdc=(
        "create_clock -name clk -period 20 [get_ports clk]\n"
        f"create_generated_clock -name div2 -source [get_ports clk] "
        f"-master_clock clk -divide_by 2 [get_pins {FLOP_CK}]\n"
    ),
    oracle=Oracle(
        fixture="G2",
        expectations=(
            _clock("clk", 1, 20.0),
            Expectation(
                id="G2-generated",
                line=2,
                command="create_generated_clock",
                verdict=PRESERVED,
                notes="source, master and divide ratio are what makes it a divided clock",
                facts=(
                    Fact(("clocks", "div2", "is_generated"), value=True),
                    Fact(("clocks", "div2", "master_clock"), "clk"),
                    Fact(("clocks", "div2", "generated", "divide_by"), 2.0),
                ),
            ),
        ),
    ),
)


CLOCK_GROUPS = Case(
    name="G3",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
create_clock -name ref_clk -period 40 [get_ports req_val]
set_clock_groups -asynchronous -group [get_clocks clk] -group [get_clocks ref_clk]
""",
    oracle=Oracle(
        fixture="G3",
        expectations=(
            _clock("clk", 1, 20.0),
            _clock("ref_clk", 2, 40.0),
            Expectation(
                id="G3-groups",
                line=3,
                command="set_clock_groups",
                verdict=PRESERVED,
                facts=(
                    Fact(("clock_groups", matching(type="asynchronous"), "type"), "asynchronous"),
                    Fact(
                        ("clock_groups", matching(type="asynchronous"), "groups"),
                        [["clk"], ["ref_clk"]],
                    ),
                ),
            ),
        ),
    ),
)


def _io_case(name: str, analysis: str, input_delay: float, output_delay: float) -> Case:
    return Case(
        name=name,
        sdc=f"""\
create_clock -name clk -period 20 [get_ports clk]
set_input_delay -{analysis} {input_delay} -clock clk [get_ports req_msg_0]
set_output_delay -{analysis} {output_delay} -clock clk [get_ports resp_msg_0]
""",
        oracle=Oracle(
            fixture=name,
            expectations=(
                _clock("clk", 1, 20.0),
                Expectation(
                    id=f"{name}-input",
                    line=2,
                    command="set_input_delay",
                    verdict=PRESERVED,
                    facts=(
                        Fact(
                            (
                                "port_constraints",
                                "req_msg_0",
                                "input_delays",
                                matching(analysis=analysis),
                                "delay",
                            ),
                            input_delay,
                        ),
                        Fact(
                            (
                                "port_constraints",
                                "req_msg_0",
                                "input_delays",
                                matching(analysis=analysis),
                                "clock",
                            ),
                            "clk",
                        ),
                    ),
                ),
                Expectation(
                    id=f"{name}-output",
                    line=3,
                    command="set_output_delay",
                    verdict=PRESERVED,
                    facts=(
                        Fact(
                            (
                                "port_constraints",
                                "resp_msg_0",
                                "output_delays",
                                matching(analysis=analysis),
                                "delay",
                            ),
                            output_delay,
                        ),
                        Fact(
                            (
                                "port_constraints",
                                "resp_msg_0",
                                "output_delays",
                                matching(analysis=analysis),
                                "clock",
                            ),
                            "clk",
                        ),
                    ),
                ),
            ),
        ),
    )


IO_DELAYS_MAX = _io_case("G4", "max", 2.5, 3.0)
IO_DELAYS_MIN = _io_case("G5", "min", 0.5, 0.2)


FALSE_PATH = Case(
    name="G6",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
create_clock -name ref_clk -period 40 [get_ports req_val]
set_false_path -from [get_clocks clk] -to [get_clocks ref_clk]
""",
    oracle=Oracle(
        fixture="G6",
        expectations=(
            _clock("clk", 1, 20.0),
            _clock("ref_clk", 2, 40.0),
            Expectation(
                id="G6-false-path",
                line=3,
                command="set_false_path",
                verdict=PRESERVED,
                facts=(
                    Fact(("path_exceptions", matching(type="false_path"), "type"), "false_path"),
                    Fact(
                        ("path_exceptions", matching(type="false_path"), "from"),
                        [{"type": "clock", "name": "clk"}],
                    ),
                    Fact(
                        ("path_exceptions", matching(type="false_path"), "to"),
                        [{"type": "clock", "name": "ref_clk"}],
                    ),
                ),
            ),
        ),
    ),
)


MULTICYCLE = Case(
    name="G7",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
create_clock -name ref_clk -period 40 [get_ports req_val]
set_multicycle_path -setup 2 -from [get_clocks clk] -to [get_clocks ref_clk]
set_multicycle_path -hold 1 -from [get_clocks clk] -to [get_clocks ref_clk]
""",
    oracle=Oracle(
        fixture="G7",
        expectations=(
            _clock("clk", 1, 20.0),
            _clock("ref_clk", 2, 40.0),
            Expectation(
                id="G7-setup",
                line=3,
                command="set_multicycle_path",
                verdict=PRESERVED,
                notes="distinct setup/hold multipliers need two commands",
                facts=(Fact(("path_exceptions", matching(setup=True), "setup_multiplier"), 2),),
            ),
            Expectation(
                id="G7-hold",
                line=4,
                command="set_multicycle_path",
                verdict=PRESERVED,
                facts=(Fact(("path_exceptions", matching(hold=True), "hold_multiplier"), 1),),
            ),
        ),
    ),
)


CLOCK_UNCERTAINTY = Case(
    name="G8",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
set_clock_uncertainty -setup 0.2 [get_clocks clk]
set_clock_uncertainty -hold 0.1 [get_clocks clk]
set_clock_uncertainty -setup 0.3 -from [get_clocks clk] -to [get_clocks clk]
""",
    oracle=Oracle(
        fixture="G8",
        expectations=(
            _clock("clk", 1, 20.0),
            Expectation(
                id="G8-clock-setup",
                line=2,
                command="set_clock_uncertainty",
                verdict=PRESERVED,
                notes="the single-clock form stores on the clock, not in the inter-clock list",
                facts=(Fact(("clocks", "clk", "setup_uncertainty"), 0.2),),
            ),
            Expectation(
                id="G8-clock-hold",
                line=3,
                command="set_clock_uncertainty",
                verdict=PRESERVED,
                facts=(Fact(("clocks", "clk", "hold_uncertainty"), 0.1),),
            ),
            Expectation(
                id="G8-pair",
                line=4,
                command="set_clock_uncertainty",
                verdict=PRESERVED,
                facts=(Fact(("clock_uncertainty", matching(setup=True), "value"), 0.3),),
            ),
        ),
    ),
)


CASE_ANALYSIS = Case(
    name="G9",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
set_case_analysis 1 [get_ports req_val]
""",
    oracle=Oracle(
        fixture="G9",
        expectations=(
            _clock("clk", 1, 20.0),
            Expectation(
                id="G9-case",
                line=2,
                command="set_case_analysis",
                verdict=PRESERVED,
                facts=(Fact(("case_analysis", "req_val"), "one"),),
            ),
        ),
    ),
)


DERATE_NORMAL = Case(
    name="G10a",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
set_timing_derate -late 0.95
set_timing_derate -early 0.90
""",
    oracle=Oracle(
        fixture="G10a",
        expectations=(
            _clock("clk", 1, 20.0),
            Expectation(
                id="G10a-late",
                line=2,
                command="set_timing_derate",
                verdict=PRESERVED,
                notes="a user-authored factor is preserved; a policy override is CHANGED",
                facts=(
                    Fact(
                        (
                            "derates",
                            matching(analysis="max", delay_kind="cell", object="design"),
                            "factor",
                        ),
                        0.95,
                    ),
                ),
            ),
            Expectation(
                id="G10a-early",
                line=3,
                command="set_timing_derate",
                verdict=PRESERVED,
                facts=(
                    Fact(
                        (
                            "derates",
                            matching(analysis="min", delay_kind="cell", object="design"),
                            "factor",
                        ),
                        0.90,
                    ),
                ),
            ),
        ),
    ),
)


#: An unknown command must be reported, not silently dropped (plan G12). The
#: command before it must survive - it does not, which is the defect below.
UNSUPPORTED_COMMAND = Case(
    name="G12",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
unknown_sdc_command
""",
    oracle=Oracle(
        fixture="G12",
        expectations=(
            Expectation(
                id="G12-unknown",
                line=2,
                command="unknown_sdc_command",
                verdict=UNSUPPORTED,
                execution_status=REJECTED,
                reason=NO_HANDLER,
            ),
            Expectation(
                id="G12-kept",
                line=1,
                command="create_clock",
                verdict=PRESERVED,
                notes="an unsupported command must not take the rest of the file with it",
                facts=(Fact(("clocks", "clk", "period"), 20.0),),
            ),
        ),
    ),
    defects={"G12-kept": LOST},
)


#: The strongest form of the retention wipe (plan §2.5): constraints that
#: definitely applied are gone once a later command fails.
RETENTION_WIPE = Case(
    name="G13",
    sdc="""\
create_clock -name clk -period 20 [get_ports clk]
set_load 0.4 [get_ports req_msg_0]
unknown_sdc_command
""",
    oracle=Oracle(
        fixture="G13",
        expectations=(
            Expectation(
                id="G13-clock",
                line=1,
                command="create_clock",
                verdict=PRESERVED,
                facts=(Fact(("clocks", "clk", "period"), 20.0),),
            ),
            Expectation(
                id="G13-load",
                line=2,
                command="set_load",
                verdict=PRESERVED,
                facts=(
                    Fact(
                        ("port_constraints", "req_msg_0", "loads", matching(wire=False), "value"),
                        0.4,
                    ),
                ),
            ),
            Expectation(
                id="G13-unknown",
                line=3,
                command="unknown_sdc_command",
                verdict=UNSUPPORTED,
                execution_status=REJECTED,
                reason=NO_HANDLER,
            ),
        ),
    ),
    defects={"G13-clock": LOST, "G13-load": LOST},
)


MATRIX = (
    MULTIPLE_CLOCKS,
    GENERATED_CLOCK,
    CLOCK_GROUPS,
    IO_DELAYS_MAX,
    IO_DELAYS_MIN,
    FALSE_PATH,
    MULTICYCLE,
    CLOCK_UNCERTAINTY,
    CASE_ANALYSIS,
    DERATE_NORMAL,
    UNSUPPORTED_COMMAND,
    RETENTION_WIPE,
)
