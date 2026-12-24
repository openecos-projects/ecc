import pytest

from chipcompiler.data.workspace.generated_clocks import generated_clock_periods
from chipcompiler.data.workspace.primary_clocks import PrimaryClock

FAST = PrimaryClock("clk", 100, "CLK", "port")
SLOW = PrimaryClock("aux", 25, "AUX", "port")


@pytest.mark.parametrize(
    "options, period",
    [
        ("-divide_by 2 -source [get_ports aux]", 80.0),
        ("-multiply_by 4 -duty_cycle 50 -source [get_ports {aux}]", 10.0),
        ("-divide_by 1 -invert -source aux", 40.0),
        ("-combinational -source [get_ports aux]", 40.0),
        ("-edges {1 3 5} -source [get_ports aux]", 80.0),
        ("-edges {1 2 3} -edge_shift {0 1 2.5} -source [get_ports aux]", 42.5),
        ("-divide_by 3 -add -master_clock AUX -source [get_pins u/CK]", 120.0),
        ("-divide_by 3 -add -master_clock [get_clocks AUX] -source [get_pins u/CK]", 120.0),
    ],
)
def test_period_follows_the_master_clock(options, period):
    text = f"create_generated_clock -name DIV {options} [get_pins {{u_div/q[0]}}]; # divider"
    assert generated_clock_periods(text, (FAST, SLOW)) == (("DIV", period),)


def test_chained_dividers_and_continuation_lines():
    text = """
    # Two ripple stages.
    create_generated_clock -name DIV2 -divide_by 2 \\
        -source [get_ports aux] [get_pins u_a/Q]
    create_generated_clock -name DIV4 -divide_by 2 -source [get_pins u_a/Q] [get_pins u_b/Q]
    """
    assert generated_clock_periods(text, (FAST, SLOW)) == (("DIV2", 80.0), ("DIV4", 160.0))


@pytest.mark.parametrize("edges, period", [("1 2 4", 13.0), ("2 3 5", 17.0), ("2 3 4", 10.0)])
def test_edges_follow_the_master_duty_cycle(edges, period):
    master = PrimaryClock("clk", 100, "CLK", "port", (0.0, 3.0))
    first = f"create_generated_clock -name A -edges {{{edges}}} -source clk a\n"
    assert generated_clock_periods(first, (master,)) == (("A", period),)
    second = "create_generated_clock -name B -edges {1 2 4} -source a b"
    with pytest.raises(ValueError, match="line 2: .* same edge"):
        generated_clock_periods(first + second, (master,))


def test_preinvert_swaps_the_master_phases():
    master = PrimaryClock("clk", 100, "CLK", "port", (0.0, 3.0))
    text = "create_generated_clock -name A -preinvert -edges {1 3 4} -source clk a"
    assert generated_clock_periods(text, (master,)) == (("A", 17.0),)


def test_edges_count_every_pulse_of_the_master():
    text = """
    create_generated_clock -name A -edges {1 2 3 4 7} -source clk a
    create_generated_clock -name B -edges {1 3 5} -source a b
    """
    assert generated_clock_periods(text, (FAST,)) == (("A", 30.0), ("B", 30.0))


def test_only_an_unambiguous_master_is_inferred():
    text = "create_generated_clock -name DIV -divide_by 2 -source [get_pins u/CK] [get_pins u/Q]"
    assert generated_clock_periods(text, (FAST,)) == (("DIV", 20.0),)
    with pytest.raises(ValueError, match="-master_clock"):
        generated_clock_periods(text, (FAST, SLOW))
    with pytest.raises(ValueError, match="no clock found for 'CPU'"):
        generated_clock_periods(text.replace("-source", "-master_clock CPU -source"), (FAST,))


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
def test_clocks_sharing_a_source_need_an_explicit_master(order):
    shared = {
        name: f"create_generated_clock -name {name} -source [get_ports clk] -master_clock CLK "
        f"-divide_by {factor} -add [get_pins u/Q]\n"
        for name, factor in (("A", 2), ("B", 3))
    }
    text = "".join(shared[name] for name in order)
    child = "create_generated_clock -name C -source [get_pins u/Q] -divide_by 2 [get_pins v/Q]"
    with pytest.raises(ValueError, match=rf"line 3: .*{', '.join(order)}.*-master_clock"):
        generated_clock_periods(text + child, (FAST,))
    for master, period in (("A", 40.0), ("B", 60.0)):
        explicit = child.replace("-divide_by", f"-master_clock {master} -divide_by")
        periods = dict(generated_clock_periods(text + explicit, (FAST,)))
        assert periods == {"A": 20.0, "B": 30.0, "C": period}


PORT = PrimaryClock("u_pll/Q", 100, "EXT", "port")
PIN = PrimaryClock("u_pll/Q", 200, "PLL", "pin")


@pytest.mark.parametrize("primary", [(PORT, PIN), (PIN, PORT)])
def test_port_and_pin_with_one_name_are_different_sources(primary):
    text = "create_generated_clock -name DIV -source {} -divide_by 2 {} [get_pins u_div/Q]"
    for query, period in (("[get_ports {u_pll/Q}]", 20.0), ("[get_pins {u_pll/Q}]", 10.0)):
        assert generated_clock_periods(text.format(query, ""), primary) == (("DIV", period),)
    with pytest.raises(ValueError, match="'u_pll/Q' is both a port and a pin"):
        generated_clock_periods(text.format("u_pll/Q", ""), primary)
    for master, period in (("EXT", 20.0), ("PLL", 10.0)):
        explicit = text.format("u_pll/Q", f"-master_clock {master}")
        assert generated_clock_periods(explicit, primary) == (("DIV", period),)


def test_port_and_pin_with_one_name_are_different_targets():
    text = """
    create_generated_clock -name A -source clk -divide_by 2 [get_pins u_pll/Q]
    create_generated_clock -name B -source [get_pins u_pll/Q] -divide_by 2 [get_pins v/Q]
    create_generated_clock -name C -source [get_ports u_pll/Q] -divide_by 2 [get_pins w/Q]
    """
    assert generated_clock_periods(text, (SLOW, FAST, PORT)) == (
        ("A", 20.0),
        ("B", 40.0),
        ("C", 20.0),
    )
    bare = "create_generated_clock -name D -source clk -add -master_clock CLK -divide_by 3 u_pll/Q"
    with pytest.raises(ValueError, match="line 5: 'u_pll/Q' is both a port and a pin"):
        generated_clock_periods(text + bare, (SLOW, FAST, PORT))


def test_second_clock_on_a_target_needs_add():
    text = """
    create_generated_clock -name A -divide_by 2 -source clk q
    create_generated_clock -name B -divide_by 3 -source clk q
    """
    with pytest.raises(ValueError, match="'q' already has clock 'A'; use -add"):
        generated_clock_periods(text, (FAST,))


@pytest.mark.parametrize(
    "command, message",
    [
        ("create_generated_clock -divide_by 2 -source clk q", "-name must be"),
        ("create_generated_clock -name CLK -divide_by 2 -source clk q", "duplicate clock name"),
        ("create_generated_clock -name D -divide_by 0 -source clk q", "positive integer"),
        ("create_generated_clock -name D -divide_by 1.5 -source clk q", "positive integer"),
        ("create_generated_clock -name D -source clk q", "exactly one of"),
        ("create_generated_clock -name D -divide_by 2 -multiply_by 2 -source clk q", "exactly one"),
        ("create_generated_clock -name D -edges {1 2} -source clk q", "at least three"),
        ("create_generated_clock -name D -edges {1 2 3 4} -source clk q", "odd number"),
        ("create_generated_clock -name D -edges {3 2 1} -source clk q", "increasing positive"),
        ("create_generated_clock -name D -divide_by 2 -phase 1 -source clk q", "unknown option"),
        ("create_generated_clock -name D -divide_by $n -source clk q", "not Tcl expressions"),
        ("create_generated_clock -name D -divide_by 2 -source clk", "expected create_generated"),
        ("create_generated_clock -name D -divide_by 2 -source clk q; puts x", "one command"),
        ("set n 2", "expected create_generated_clock"),
        ("create_generated_clock -name D -divide_by 2 q", "-source must be"),
        ("create_generated_clock -name D -divide_by 2 -source {} q", "-source must be"),
        ("create_generated_clock -name D -divide_by 2 -source {a b} q", "-source must be"),
        ("create_generated_clock -name D -divide_by 2 -source u* q", "-source must be"),
        (
            "create_generated_clock -name D -divide_by 2 -source [get_clocks CLK] q",
            "-source cannot be a get_clocks query",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -master_clock [get_ports clk] -source a q",
            "-master_clock cannot be a get_ports query",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -source clk [get_clocks CLK]",
            "target cannot be a get_clocks query",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -source [get_nets clk] q",
            "-source cannot be a get_nets query",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -source clk [get_pins u*/Q]",
            "must be a literal port or pin",
        ),
        ("create_generated_clock -name D -combinational -divide_by 2 -source clk q", "exactly one"),
        ("create_generated_clock -name D -divide_by 1e999 -source clk q", "not a finite"),
        ("create_generated_clock -name D -edges {1 3 1e999} -source clk q", "not a finite"),
        ("create_generated_clock -name D -divide_by 1e308 -source clk q", "must be finite"),
        (
            "create_generated_clock -name D -edges {1 3 5} -edge_shift {0 0 1e999} -source clk q",
            "not a finite",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -edge_shift {0 0 0} -source clk q",
            "-edge_shift requires -edges",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -duty_cycle 50 -source clk q",
            "-duty_cycle requires -multiply_by",
        ),
        (
            "create_generated_clock -name D -multiply_by 2 -duty_cycle 150 -source clk q",
            "between 0 and 100",
        ),
        (
            "create_generated_clock -name D -divide_by 2 -add -source clk q",
            "-add requires -master_clock",
        ),
        (
            "create_generated_clock -name D -edges {1 3 5} -invert -source clk q",
            "-invert cannot be used",
        ),
    ],
)
def test_invalid_or_dynamic_generated_clock_is_not_guessed(command, message):
    with pytest.raises(ValueError, match=message):
        generated_clock_periods(command, (FAST,))
