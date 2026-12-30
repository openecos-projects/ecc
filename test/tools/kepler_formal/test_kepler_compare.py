#!/usr/bin/env python
from typing import Any

from chipcompiler.data import (
    PDK,
    OriginDesign,
    StepEnum,
    Workspace,
)


def test_prepare_compare_netlists_uses_liberty_supplies_and_lef_physical_classes(tmp_path):
    from chipcompiler.tools.kepler_formal import builder, runner

    workspace = Workspace(
        directory=tmp_path / "ws",
        design=OriginDesign(name="gcd", top_module="gcd"),
        pdk=PDK(name="ics55", libs=[tmp_path / "stdcell.lib"]),
    )
    lef = tmp_path / "io.lef"
    lef.write_text(
        "MACRO PCORNER\n  CLASS ENDCAP BOTTOMLEFT ;\nEND PCORNER\n"
        "MACRO PFILL10\n  CLASS PAD SPACER ;\nEND PFILL10\n"
    )
    workspace.pdk.lefs = [lef]
    workspace.pdk.libs[0].write_text(
        "library(test) {\n"
        "  cell (BUFX24_9TLVT) {\n"
        "    pg_pin (VDD) { pg_type : primary_power; }\n"
        "    pg_pin (VSS) { pg_type : primary_ground; }\n"
        "  }\n"
        "}\n"
    )
    netlist_text = (
        "module gcd(input a, output y);\n"
        "  BUFX24_9TLVT u0 (.A(a), .VDD(VDD), .VSS(VSS), .Y(y));\n"
        "  PCORNER corner ();\n"
        "  PFILL10 filler ();\n"
        "endmodule\n"
    )
    gate = tmp_path / "Synthesis_yosys" / "output" / "gcd_Synthesis.v"
    gate.parent.mkdir(parents=True)
    gate.write_text(netlist_text)
    golden = gate.with_name("gcd_Synthesis_golden.v")
    golden.write_text(netlist_text)
    step: Any = builder.build_step(
        workspace=workspace,
        step_name=StepEnum.LEC.value,
        input_def=None,
        input_verilog=gate,
        golden_verilog=golden,
    )
    builder.build_step_space(step)

    prepared_golden, prepared_gate = runner._prepare_compare_netlists(workspace, step)

    expected = ["module gcd(input a, output y);", "  BUFX24_9TLVT u0 (.A(a), .Y(y));", "endmodule"]
    for prepared in (prepared_golden, prepared_gate):
        assert [line for line in prepared.read_text().splitlines() if line.strip()] == expected
    assert (golden.read_text(), gate.read_text()) == (netlist_text, netlist_text)
