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


def _module(pins=("u0/Y", "u1/A", "PIN/y")):
    module = Mock(spec=ECCToolsModule)
    module.net_pin_names.return_value = list(pins)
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

    assert applied[0] == "create_net(n1__eco_buf0_in)"
    assert module.method_calls == [
        call.net_pin_names("n1"),
        call.create_net("n1__eco_buf0_in"),
        call.create_net("n1__eco_buf0_out"),
        call.create_inst("eco_buf0", "BUF2", 3000, 0, "N", status="PLACED"),
        call.connect_pin_to_net("u0", "Y", "n1__eco_buf0_in"),
        call.connect_pin_to_net("eco_buf0", "A", "n1__eco_buf0_in"),
        call.connect_pin_to_net("eco_buf0", "Y", "n1__eco_buf0_out"),
        # Instance and IO loads both move to the buffer output.
        call.connect_pin_to_net("u1", "A", "n1__eco_buf0_out"),
        call.connect_pin_to_net("PIN", "y", "n1__eco_buf0_out"),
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


def test_insert_buffer_names_the_calls_that_already_ran():
    module = _module()
    module.connect_pin_to_net.return_value = False

    with pytest.raises(EcoApplyError, match=r"create_net\(n1__eco_buf0_in\)"):
        insert_buffer(module, _edit())


def test_insert_buffer_validates_names_and_orientations():
    assert insert_buffer_errors(_edit()) == []
    assert any("name" in error for error in insert_buffer_errors(_edit(cell_master="")))
    assert any("orient" in error for error in insert_buffer_errors(_edit(orient="X")))
    assert any("input_net" in error for error in insert_buffer_errors(_edit(input_net="a b")))
