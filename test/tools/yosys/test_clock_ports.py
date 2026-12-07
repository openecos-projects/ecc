#!/usr/bin/env python
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chipcompiler.tools.yosys.clock_ports import missing_clock_ports

NETLIST = "module gcd(clk, req_msg_0, resp_val);\n  input clk;\nendmodule\n"


def _workspace(sdc: dict, *, user_sdc: Path | None = None) -> Any:
    return SimpleNamespace(
        design=SimpleNamespace(name="gcd", top_module="gcd"),
        pdk=SimpleNamespace(sdc=user_sdc),
        parameters=SimpleNamespace(data={"sdc": sdc}),
    )


@pytest.fixture
def netlist(tmp_path):
    path = tmp_path / "gcd_synthesis.v"
    path.write_text(NETLIST)
    return path


@pytest.mark.parametrize(
    ("sdc", "problems"),
    [
        ({"primary_clocks": "create_clock -name CLK_clk -period 10 [get_ports clk]"}, []),
        (
            {"primary_clocks": "create_clock -name CLK_clk -period 10 [get_ports clock_x]"},
            [
                "clock target 'clock_x' of the timing constraints is not a port of "
                "top module 'gcd'; closest ports: clk"
            ],
        ),
        (
            {"clock_list": "clock_x TYP:100"},
            [
                "clock target 'clock_x' of the timing constraints is not a port of "
                "top module 'gcd'; closest ports: clk"
            ],
        ),
        (
            {"primary_clocks": "create_clock -name CLK_clk -period 10 [get_ports zz]"},
            [
                "clock target 'zz' of the timing constraints is not a port of top module "
                "'gcd'; for a design without a clock, set flow.no_clock = true and unset "
                "design.sdc"
            ],
        ),
        # Pins are not checked: a get_pins clock, or a hierarchical legacy row.
        ({"primary_clocks": "create_clock -name CLK_q -period 10 [get_pins u_div/q_reg/Q]"}, []),
        ({"clock_list": "u_div/q_reg/Q TYP:100"}, []),
    ],
)
def test_clock_targets_are_checked_against_the_top_module_ports(netlist, sdc, problems):
    assert missing_clock_ports(_workspace(sdc), netlist) == problems


def test_a_user_sdc_is_left_to_its_author(tmp_path, netlist):
    user_sdc = tmp_path / "user.sdc"
    user_sdc.write_text("create_clock -name CLK -period 10 [get_ports clock_x]\n")
    workspace = _workspace(
        {"primary_clocks": "create_clock -name CLK -period 10 [get_ports clock_x]"},
        user_sdc=user_sdc,
    )

    assert missing_clock_ports(workspace, netlist) == []
