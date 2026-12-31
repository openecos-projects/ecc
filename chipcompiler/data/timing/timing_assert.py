"""TA-1: hand-computed timing assertions (plan §4.3).

The purpose is arithmetic a human can check. iSTA reports slack; this module
holds the numbers a reviewer computed by hand and the *decomposition* the path
must break into, so a sum that is right for the wrong reason still fails.

The values below are signed off. They are not tuned to whatever iSTA returns:

    ideal clock T = 10.0 ns, zero skew/latency/uncertainty
    T_setup = T_hold = 0
    clk->Q max/min = 1.0 / 0.8 ns      (cell DFF)
    comb A->Z max/min = 3.0 / 1.2 ns   (cell COMB)
    path: regA/CLK -> (comb) -> regB/D

    TA-1a  no constraint       setup 10 - 4.0 = 6.0    hold 2.0 - 0     = 2.0
    TA-1b  -setup 2            setup 20 - 4.0 = 16.0   hold 2.0 - 10    = -8.0
    TA-1c  -setup 2 and -hold 1 (two commands)
                               setup 20 - 4.0 = 16.0   hold 2.0 - 0     = 2.0

Slack is compared with a tolerance because the engine carries floating point
through a liberty table; the decomposition is compared the same way.
"""

from dataclasses import dataclass

#: Slacks are hand-computed; the engine's floating point is allowed this much
#: drift and no more. Widening it would hide a real arithmetic difference.
TOLERANCE = 1e-6


@dataclass(frozen=True)
class ArcExpectation:
    """One arc a path must decompose into."""

    #: Cell that owns the arc, e.g. "DFF".
    cell: str
    #: Delay that arc must contribute, in ns.
    delay: float


@dataclass(frozen=True)
class CheckExpectation:
    """What one check (setup or hold) must reach."""

    check: str
    slack: float
    #: The path's arcs, in path order. Checked as a multiset of cell+delay so a
    #: reordering of the points cannot make a wrong decomposition pass.
    arcs: tuple[ArcExpectation, ...]


@dataclass(frozen=True)
class TimingExpectation:
    """One hand-computed case."""

    name: str
    endpoint: str
    checks: tuple[CheckExpectation, ...]


def check_timing(paths: list[dict], expectation: TimingExpectation) -> tuple[str, ...]:
    """Compare iSTA's slack rows against a hand-computed case; empty means green.

    Every row must be described: an unexpected path is not a pass, and a check
    described twice is a contradiction. Silently picking one would hide a
    regression behind the row that happened to match.

    ``paths`` is what ``ecc_py.sta_slack()`` returns. Every check in the
    expectation must be present and match, and each must decompose into exactly
    the arcs the hand computation assumed - a correct total reached through the
    wrong arcs is a failure, not a pass.
    """
    problems = []
    seen: set[str] = set()
    for row in paths:
        key = f"{row['endpoint']}/{row['check']}"
        if key in seen:
            problems.append(f"{expectation.name}: duplicate row {key}")
        seen.add(key)
    for row in paths:
        wanted = [c for c in expectation.checks if c.check == row["check"]]
        if row["endpoint"] != expectation.endpoint or not wanted:
            problems.append(
                f"{expectation.name}: unexpected row {row['endpoint']}/{row['check']} "
                f"(slack {row['slack_ns']})"
            )
    by_check = {row["check"]: row for row in paths if row["endpoint"] == expectation.endpoint}
    for wanted in expectation.checks:
        label = f"{expectation.name}/{wanted.check}"
        row = by_check.get(wanted.check)
        if row is None:
            problems.append(f"{label}: no {wanted.check} path at {expectation.endpoint}")
            continue
        if abs(row["slack_ns"] - wanted.slack) > TOLERANCE:
            problems.append(f"{label}: slack {row['slack_ns']}, hand-computed {wanted.slack}")
        actual = sorted(
            (point["cell"], round(point["arc_delay_ns"], 9))
            for point in row["points"]
            if point["arc_delay_ns"] > TOLERANCE
        )
        wanted_arcs = sorted((arc.cell, round(arc.delay, 9)) for arc in wanted.arcs)
        if actual != wanted_arcs:
            problems.append(f"{label}: decomposes into {actual}, hand-computed {wanted_arcs}")
    return tuple(problems)


CLK_TO_Q_MAX = ArcExpectation("DFF", 1.0)
CLK_TO_Q_MIN = ArcExpectation("DFF", 0.8)
COMB_MAX = ArcExpectation("COMB", 3.0)
COMB_MIN = ArcExpectation("COMB", 1.2)

#: The signed-off hand values (plan §4.3).
TA_1A = TimingExpectation(
    name="TA-1a",
    endpoint="regB:D",
    checks=(
        CheckExpectation("setup", 6.0, (CLK_TO_Q_MAX, COMB_MAX)),
        CheckExpectation("hold", 2.0, (CLK_TO_Q_MIN, COMB_MIN)),
    ),
)

TA_1B = TimingExpectation(
    name="TA-1b",
    endpoint="regB:D",
    checks=(
        CheckExpectation("setup", 16.0, (CLK_TO_Q_MAX, COMB_MAX)),
        CheckExpectation("hold", -8.0, (CLK_TO_Q_MIN, COMB_MIN)),
    ),
)

TA_1C = TimingExpectation(
    name="TA-1c",
    endpoint="regB:D",
    checks=(
        CheckExpectation("setup", 16.0, (CLK_TO_Q_MAX, COMB_MAX)),
        CheckExpectation("hold", 2.0, (CLK_TO_Q_MIN, COMB_MIN)),
    ),
)

TIMING_CASES = (TA_1A, TA_1B, TA_1C)

#: The constraints each case runs. TA-1c is two commands because iSTA takes one
#: positional multiplier per set_multicycle_path (see the plan's TA-1 note).
CASE_CONSTRAINTS = {
    "TA-1a": "",
    "TA-1b": "set_multicycle_path -setup 2 -from [get_clocks clk] -to [get_clocks clk]\n",
    "TA-1c": (
        "set_multicycle_path -setup 2 -from [get_clocks clk] -to [get_clocks clk]\n"
        "set_multicycle_path -hold 1 -from [get_clocks clk] -to [get_clocks clk]\n"
    ),
}

#: The clock every case starts from, at the hand-computed period.
CASE_CLOCK = "create_clock -name clk -period 10 [get_ports clk]\n"
