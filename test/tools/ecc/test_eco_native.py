"""Python-to-native interface tests for declarative buffer insertion.

The LEF/DEF/Liberty fixture is synthetic (not foundry data): a run verifies
execution and data handling of the public ECO surface against the real idb
primitives in the pinned ecc-tools wheel. Connectivity and inventory
snapshots come from the native netlist writer, so a rejected or rolled-back
edit must leave the written netlist byte-identical.
"""

from dataclasses import replace
from textwrap import dedent

import pytest

from chipcompiler.tools.ecc.eco import (
    EcoApplyError,
    EcoPlanError,
    EcoRollbackIncomplete,
    InsertBuffer,
    insert_buffer,
)
from chipcompiler.tools.ecc.module import ECCToolsModule


def _macro(name: str) -> str:
    return dedent(
        f"""
        MACRO {name}
          CLASS CORE ;
          ORIGIN 0 0 ;
          SIZE 1.0 BY 1.0 ;
          SYMMETRY X Y ;
          SITE core ;
          PIN A
            DIRECTION INPUT ;
            PORT
              LAYER Metal1 ;
                RECT 0.1 0.1 0.2 0.2 ;
            END
          END A
          PIN Y
            DIRECTION OUTPUT ;
            PORT
              LAYER Metal1 ;
                RECT 0.8 0.1 0.9 0.2 ;
            END
          END Y
        END {name}
        """
    )


@pytest.fixture
def ecc(tmp_path):
    pytest.importorskip("ecc_tools_bin.ecc_py")

    tech_lef = tmp_path / "tech.lef"
    tech_lef.write_text(
        dedent(
            """
            VERSION 5.8 ;
            BUSBITCHARS "[]" ;
            DIVIDERCHAR "/" ;
            UNITS
              DATABASE MICRONS 1000 ;
            END UNITS
            MANUFACTURINGGRID 0.005 ;
            LAYER Metal1
              TYPE ROUTING ;
              DIRECTION HORIZONTAL ;
              PITCH 0.2 ;
              WIDTH 0.1 ;
              SPACING 0.1 ;
            END Metal1
            SITE core
              CLASS CORE ;
              SIZE 1 BY 1 ;
              SYMMETRY X Y ;
            END core
            """
        ),
        encoding="utf-8",
    )
    cells_lef = tmp_path / "cells.lef"
    cells_lef.write_text(
        'VERSION 5.8 ;\nBUSBITCHARS "[]" ;\nDIVIDERCHAR "/" ;\n'
        "UNITS\n  DATABASE MICRONS 1000 ;\nEND UNITS\n"
        + _macro("INV2")
        + _macro("BUF2")
        + "END LIBRARY\n",
        encoding="utf-8",
    )
    rows = "".join(
        f"ROW ROW{row} core 0 {row * 1000} N DO 300 BY 1 STEP 1000 0 ;\n" for row in range(20)
    )
    top_def = tmp_path / "top.def"
    top_def.write_text(
        dedent(
            """
            VERSION 5.8 ;
            DIVIDERCHAR "/" ;
            BUSBITCHARS "[]" ;
            DESIGN top ;
            UNITS DISTANCE MICRONS 1000 ;
            DIEAREA ( 0 0 ) ( 300000 20000 ) ;
            """
        )
        + rows
        + dedent(
            """
            PINS 2 ;
            - a + NET a + DIRECTION INPUT + USE SIGNAL + PLACED ( 0 10000 ) N ;
            - y + NET y + DIRECTION OUTPUT + USE SIGNAL + PLACED ( 300000 10000 ) N ;
            END PINS
            COMPONENTS 3 ;
            - u0 INV2 + PLACED ( 1000 1000 ) N ;
            - u1 BUF2 + PLACED ( 2000 1000 ) N ;
            - block/u1 INV2 + PLACED ( 3000 1000 ) N ;
            END COMPONENTS
            NETS 3 ;
            - a ( PIN a ) ( u0 A ) ( block/u1 A ) ;
            - n1 ( u0 Y ) ( u1 A ) ;
            - y ( u1 Y ) ( PIN y ) ;
            END NETS
            END DESIGN
            """
        ),
        encoding="utf-8",
    )

    liberty = tmp_path / "cells.lib"
    liberty.write_text(
        dedent(
            """
            library (eco) {
              delay_model : table_lookup;
              time_unit : "1ns";
              capacitive_load_unit (1, pf);
              cell (BUF2) {
                pin (A) { direction : input; }
                pin (Y) { direction : output; function : "A"; }
              }
              cell (INV2) {
                pin (A) { direction : input; }
                pin (Y) { direction : output; function : "!A"; }
              }
            }
            """
        ),
        encoding="utf-8",
    )
    module = ECCToolsModule()
    module.reset_data()
    module.init_techlef(str(tech_lef))
    module.init_lefs([str(cells_lef)])
    assert module.read_def(str(top_def))
    assert module.ecc.lib_init([str(liberty)])
    try:
        yield module, tmp_path
    finally:
        module.close()


def _pins(module, *net_names: str) -> dict[str, list[str]]:
    return {net_name: sorted(module.net_pin_names(net_name)) for net_name in net_names}


def _netlist(module, tmp_path, name: str) -> str:
    netlist = tmp_path / name
    module.verilog_save(str(netlist))
    return netlist.read_text(encoding="utf-8")


def test_insert_buffer_moves_the_driver_and_every_load(ecc):
    module, _ = ecc

    applied = insert_buffer(
        module,
        InsertBuffer(name="eco_buf0", cell_master="BUF2", net="n1", driver_pin="u0/Y", x=3000, y=0),
    )

    assert applied == [
        "create_net(n1__eco_buf0_in)",
        "create_net(n1__eco_buf0_out)",
        "create_inst(eco_buf0 BUF2 3000 0 N)",
        "connect_pin_to_net(u0 Y n1__eco_buf0_in)",
        "connect_pin_to_net(eco_buf0 A n1__eco_buf0_in)",
        "connect_pin_to_net(eco_buf0 Y n1__eco_buf0_out)",
        "connect_pin_to_net(u1 A n1__eco_buf0_out)",
    ]
    assert _pins(module, "n1", "n1__eco_buf0_in", "n1__eco_buf0_out") == {
        "n1": [],
        "n1__eco_buf0_in": ["eco_buf0/A", "u0/Y"],
        "n1__eco_buf0_out": ["eco_buf0/Y", "u1/A"],
    }


def test_insert_buffer_accepts_io_drivers_hierarchical_loads_and_explicit_nets(ecc):
    module, _ = ecc

    insert_buffer(
        module,
        InsertBuffer(
            name="eco_buf1",
            cell_master="BUF2",
            net="a",
            driver_pin="PIN/a",
            input_net="buf_in",
            output_net="buf_out",
            x=5000,
            y=0,
        ),
    )

    assert _pins(module, "a", "buf_in", "buf_out") == {
        "a": [],
        "buf_in": ["PIN/a", "eco_buf1/A"],
        "buf_out": ["block/u1/A", "eco_buf1/Y", "u0/A"],
    }


def test_insert_buffer_rejects_name_collisions_before_touching_the_design(ecc):
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")
    for edit, code in (
        (
            InsertBuffer(
                name="eco_buf0", cell_master="BUF2", net="n1", driver_pin="u0/Y", output_net="y"
            ),
            "OUTPUT_NET_EXISTS",
        ),
        (
            InsertBuffer(name="u1", cell_master="BUF2", net="n1", driver_pin="u0/Y"),
            "INSTANCE_EXISTS",
        ),
    ):
        with pytest.raises(EcoPlanError, match=code):
            insert_buffer(module, edit)
        assert _netlist(module, tmp_path, "after.v") == before

    # A generated net name that already exists is rejected just the same.
    assert module.create_net("n1__eco_buf0_in")
    before = _netlist(module, tmp_path, "before.v")
    with pytest.raises(EcoPlanError, match="INPUT_NET_EXISTS"):
        insert_buffer(
            module, InsertBuffer(name="eco_buf0", cell_master="BUF2", net="n1", driver_pin="u0/Y")
        )
    assert _netlist(module, tmp_path, "after.v") == before


def test_insert_buffer_rejects_a_load_declared_as_the_driver(ecc):
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")

    with pytest.raises(EcoPlanError, match="INVALID_SOURCE_DRIVER"):
        insert_buffer(
            module, InsertBuffer(name="eco_buf0", cell_master="BUF2", net="n1", driver_pin="u1/A")
        )

    assert _netlist(module, tmp_path, "after.v") == before


def test_insert_buffer_rejects_an_inverter_with_matching_pin_names(ecc):
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")
    edit = InsertBuffer(name="eco_buf0", cell_master="INV2", net="n1", driver_pin="u0/Y")
    with pytest.raises(EcoPlanError, match="BUFFER_MASTER_NOT_NONINVERTING_BUFFER"):
        insert_buffer(module, edit)
    assert _netlist(module, tmp_path, "after.v") == before


def test_insert_buffer_rejects_an_unknown_pin_before_touching_the_design(ecc):
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")
    edit = InsertBuffer(
        name="eco_buf0",
        cell_master="BUF2",
        net="n1",
        driver_pin="u0/Y",
        x=3000,
        y=0,
        output_pin="ZZ",
    )

    # ZZ is not a BUF2 pin, so the native preflight refuses the batch now
    # instead of letting the wire step discover it mid-edit.
    with pytest.raises(EcoPlanError, match="BUFFER_OUTPUT_PIN_MISMATCH"):
        insert_buffer(module, edit)

    assert _netlist(module, tmp_path, "after.v") == before

    insert_buffer(module, replace(edit, output_pin="Y"))
    assert _pins(module, "n1", "n1__eco_buf0_in", "n1__eco_buf0_out") == {
        "n1": [],
        "n1__eco_buf0_in": ["eco_buf0/A", "u0/Y"],
        "n1__eco_buf0_out": ["eco_buf0/Y", "u1/A"],
    }


def test_insert_buffer_rejects_reversed_pins_before_touching_the_design(ecc):
    """BUF2 drives on Y and loads on A; swapping them must not be applied."""
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")
    edit = InsertBuffer(
        name="eco_buf0",
        cell_master="BUF2",
        net="n1",
        driver_pin="u0/Y",
        x=3000,
        y=0,
        input_pin="Y",
        output_pin="A",
    )

    with pytest.raises(EcoPlanError, match="REVERSED_BUFFER_PINS"):
        insert_buffer(module, edit)

    # The design is untouched: no second driver on the input net and no
    # undriven output net, because neither net was ever created.
    assert _netlist(module, tmp_path, "after.v") == before

    # The rejection costs nothing: the same IDB accepts the corrected edit.
    insert_buffer(module, replace(edit, input_pin="A", output_pin="Y"))
    assert _pins(module, "n1", "n1__eco_buf0_in", "n1__eco_buf0_out") == {
        "n1": [],
        "n1__eco_buf0_in": ["eco_buf0/A", "u0/Y"],
        "n1__eco_buf0_out": ["eco_buf0/Y", "u1/A"],
    }


def test_insert_buffer_rejects_identical_pins_before_touching_the_design(ecc):
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")
    edit = InsertBuffer(
        name="eco_buf0",
        cell_master="BUF2",
        net="n1",
        driver_pin="u0/Y",
        x=3000,
        y=0,
        input_pin="A",
        output_pin="A",
    )

    with pytest.raises(EcoPlanError, match="must differ"):
        insert_buffer(module, edit)

    assert _netlist(module, tmp_path, "after.v") == before

    # The rejection costs nothing: the same IDB accepts the corrected edit.
    insert_buffer(module, replace(edit, output_pin="Y"))
    assert _pins(module, "n1", "n1__eco_buf0_in", "n1__eco_buf0_out") == {
        "n1": [],
        "n1__eco_buf0_in": ["eco_buf0/A", "u0/Y"],
        "n1__eco_buf0_out": ["eco_buf0/Y", "u1/A"],
    }


def test_insert_buffer_undoes_an_exception_from_the_binding(ecc):
    """A binding that raises strands the same partial edit as one returning
    False, so it has to take the same cleanup path."""
    module, tmp_path = ecc
    before = _netlist(module, tmp_path, "before.v")
    edit = InsertBuffer(
        name="eco_buf0",
        cell_master="BUF2",
        net="n1",
        driver_pin="u0/Y",
        x=3000,
        y=0,
    )

    real_connect = module.connect_pin_to_net

    def exploding_connect(inst_name, pin_name, net_name):
        if inst_name == "eco_buf0" and pin_name == "Y":
            raise RuntimeError("injected connect failure")
        return real_connect(inst_name, pin_name, net_name)

    module.connect_pin_to_net = exploding_connect
    try:
        with pytest.raises(RuntimeError, match="injected connect failure"):
            insert_buffer(module, edit)
    finally:
        module.connect_pin_to_net = real_connect

    # The original failure is what surfaces, and the design is byte-identical:
    # the driver is back on n1 and neither cut net survived.
    assert _netlist(module, tmp_path, "after.v") == before
    assert _pins(module, "n1") == {"n1": ["u0/Y", "u1/A"]}

    # The same IDB still accepts the edit once the injection is gone.
    insert_buffer(module, edit)
    assert _pins(module, "n1", "n1__eco_buf0_in", "n1__eco_buf0_out") == {
        "n1": [],
        "n1__eco_buf0_in": ["eco_buf0/A", "u0/Y"],
        "n1__eco_buf0_out": ["eco_buf0/Y", "u1/A"],
    }


def test_insert_buffer_reports_a_refused_restore_during_cleanup(ecc):
    """A rollback step that is refused has to be reported, and must not take
    the pin it failed to restore down with it."""
    module, _tmp_path = ecc
    edit = InsertBuffer(
        name="eco_buf0",
        cell_master="BUF2",
        net="n1",
        driver_pin="u0/Y",
        x=3000,
        y=0,
    )

    real_connect = module.connect_pin_to_net

    def flaky_connect(inst_name, pin_name, net_name):
        if inst_name == "eco_buf0" and pin_name == "Y":
            raise RuntimeError("injected connect failure")
        # The driver's own way back to the cut net is refused during cleanup.
        if inst_name == "u0" and pin_name == "Y" and net_name == "n1":
            return False
        return real_connect(inst_name, pin_name, net_name)

    module.connect_pin_to_net = flaky_connect
    try:
        with pytest.raises(EcoRollbackIncomplete, match=r"restore u0/Y to n1") as raised:
            insert_buffer(module, edit)
    finally:
        module.connect_pin_to_net = real_connect

    # The caller can tell an incomplete rollback from a clean one by type.
    assert isinstance(raised.value, EcoApplyError)
    assert raised.value.undone
    assert any("restore u0/Y to n1" in step for step in raised.value.undone)

    assert "reload a known-good design before retrying" in str(raised.value)
    # The failure that started the edit survives as the cause.
    assert isinstance(raised.value.__cause__, RuntimeError)

    # The pin we could not restore keeps its connection: the net holding it is
    # not deleted under it, so nothing is lost beyond the step we report.
    assert _pins(module, "n1__eco_buf0_in") == {"n1__eco_buf0_in": ["u0/Y"]}

    # The rest of the cleanup still ran: the buffer instance is gone, so its
    # own pin no longer appears on that net.
    assert _pins(module, "n1") == {"n1": ["u1/A"]}
