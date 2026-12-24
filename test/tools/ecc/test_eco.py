"""Declarative buffer-insertion ECO edits (tools/ecc/eco.py)."""

from unittest.mock import Mock, call

import pytest

from chipcompiler.tools.ecc.eco import (
    EcoApplyError,
    EcoPlanError,
    InsertBuffer,
    insert_buffer,
    insert_buffer_errors,
)
from chipcompiler.tools.ecc.module import ECCToolsModule


def _summary(*rejections: tuple[int, str]) -> dict:
    return {
        "status": "failed",
        "message": "buffer preflight rejected one or more actions; database unchanged",
        "rejected_actions": [{"index": index, "reason": reason} for index, reason in rejections],
    }


#: The native preflight summary for a plan whose new net names are free.
_FREE_NAMES = _summary(
    (0, "source net does not exist"),
    (1, "source net does not exist"),
    (3, "action_kind must be buffer_insert"),
)


def _module(pins=("u0/Y", "block/u1/A", "PIN/y")):
    module = Mock(spec=ECCToolsModule)
    module.net_pin_names.return_value = list(pins)
    module.idb_get.return_value = False
    module.pydb.return_value.apply_buffer_actions.return_value = dict(_FREE_NAMES)
    return module


def _edit(**overrides):
    fields = {
        "name": "eco_buf0",
        "cell_master": "BUF2",
        "net": "n1",
        "driver_pin": "u0/Y",
        "x": 3000,
        "y": 0,
    }
    fields.update(overrides)
    return InsertBuffer(**fields)


def test_insert_buffer_rewires_driver_and_loads_in_order():
    module = _module()

    applied = insert_buffer(module, _edit())

    # Hierarchical instance names split at the last slash; IO loads keep "PIN".
    assert applied == [
        "create_net(n1__eco_buf0_in)",
        "create_net(n1__eco_buf0_out)",
        "create_inst(eco_buf0 BUF2 3000 0 N)",
        "connect_pin_to_net(u0 Y n1__eco_buf0_in)",
        "connect_pin_to_net(eco_buf0 A n1__eco_buf0_in)",
        "connect_pin_to_net(eco_buf0 Y n1__eco_buf0_out)",
        "connect_pin_to_net(block/u1 A n1__eco_buf0_out)",
        "connect_pin_to_net(PIN y n1__eco_buf0_out)",
    ]


def test_insert_buffer_reports_an_invalid_plan_before_touching_the_design():
    module = _module()

    for edit in (
        _edit(name="bad name"),
        _edit(orient="X"),
        _edit(input_net="same", output_net="same"),
    ):
        with pytest.raises(EcoPlanError):
            insert_buffer(module, edit)
    assert module.net_pin_names.call_count == 0
    assert module.create_net.call_count == 0


def test_insert_buffer_requires_the_declared_driver_on_the_net():
    module = _module(pins=("u0/Y", "u1/A"))

    with pytest.raises(EcoPlanError, match="driver pin"):
        insert_buffer(module, _edit(driver_pin="u7/Q"))
    assert module.create_net.call_count == 0


def test_insert_buffer_rejects_name_collisions_before_touching_the_design():
    # A name probe whose net exists is refused for anything but "no such net".
    for match, rejections in (
        (
            "input_net already exists",
            [(0, "driver pin is not the source net driver"), (1, "source net does not exist")],
        ),
        (
            "output_net already exists",
            [(0, "source net does not exist"), (1, "driver pin is not the source net driver")],
        ),
    ):
        module = _module()
        module.pydb.return_value.apply_buffer_actions.return_value = _summary(
            *rejections, (3, "action_kind must be buffer_insert")
        )

        with pytest.raises(EcoPlanError, match=match):
            insert_buffer(module, _edit())
        assert module.create_net.call_count == 0
        assert module.create_inst.call_count == 0

    module = _module()
    module.idb_get.return_value = True
    with pytest.raises(EcoPlanError, match="name already exists"):
        insert_buffer(module, _edit())
    assert module.create_net.call_count == 0
    assert module.create_inst.call_count == 0


def test_insert_buffer_reports_the_native_preflight_verdict():
    module = _module()
    module.pydb.return_value.apply_buffer_actions.return_value = _summary(
        (0, "source net does not exist"),
        (1, "source net does not exist"),
        (2, "driver pin is not the source net driver"),
        (3, "action_kind must be buffer_insert"),
    )

    with pytest.raises(EcoPlanError, match="driver pin is not the source net driver"):
        insert_buffer(module, _edit())
    assert module.create_net.call_count == 0


def test_insert_buffer_undoes_the_partial_edit_when_a_call_refuses():
    module = _module()
    # The cleanup asks the design whether each created net is empty before
    # deleting it, so only the cut net may report pins.
    module.net_pin_names.side_effect = (
        lambda net: ["u0/Y", "block/u1/A", "PIN/y"] if net == "n1" else []
    )
    module.connect_pin_to_net.side_effect = lambda inst, pin, net: pin != "ZZ"

    with pytest.raises(EcoApplyError, match=r"ECO stopped at connect_pin_to_net\(eco_buf0 ZZ"):
        insert_buffer(module, _edit(output_pin="ZZ"))

    # The driver moved before the failing call and is put back on the cut net;
    # the created objects are removed and the loads never moved.
    assert module.connect_pin_to_net.call_args_list == [
        call("u0", "Y", "n1__eco_buf0_in"),
        call("eco_buf0", "A", "n1__eco_buf0_in"),
        call("eco_buf0", "ZZ", "n1__eco_buf0_out"),
        call("u0", "Y", "n1"),
    ]
    assert module.delete_inst.call_args_list == [call("eco_buf0")]
    assert module.delete_net.call_args_list == [call("n1__eco_buf0_out"), call("n1__eco_buf0_in")]


def test_insert_buffer_validates_names_and_orientations():
    assert insert_buffer_errors(_edit()) == []
    assert any("name" in error for error in insert_buffer_errors(_edit(cell_master="")))
    assert any("orient" in error for error in insert_buffer_errors(_edit(orient="X")))
    assert any("input_net" in error for error in insert_buffer_errors(_edit(input_net="a b")))
    assert any(
        "must differ" in error
        for error in insert_buffer_errors(_edit(input_pin="A", output_pin="A"))
    )
