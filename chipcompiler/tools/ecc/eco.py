"""Declarative post-route buffer insertion applied through the ECC module.

An ECO plan names the buffer to insert and the net to cut. The application
validates the whole plan before it touches the design, then rewires one pin
at a time through the idb ECO primitives (``connect_pin_to_net`` moves a pin
off its old net), so the netlist after the edit is the declared one.

The engine is the building block for a future ECO flow step and CLI surface;
it deliberately owns no flow state.
"""

import re
from dataclasses import dataclass

from chipcompiler.tools.ecc.module import ECCToolsModule

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$./\[\]]*$")


class EcoPlanError(ValueError):
    """The declared ECO edit is invalid; nothing was applied."""


class EcoApplyError(RuntimeError):
    """An ECO edit stopped partway; the applied calls are listed."""


@dataclass(frozen=True)
class InsertBuffer:
    """One buffer inserted into a net: the driver feeds the buffer input, every
    load moves to the buffer output."""

    name: str
    cell_master: str
    net: str
    #: ``inst/pin`` or ``PIN/pin``: the pin that keeps driving the cut net.
    driver_pin: str
    input_net: str = ""
    output_net: str = ""
    input_pin: str = "A"
    output_pin: str = "Y"
    x: int = 0
    y: int = 0
    orient: str = "N"

    @property
    def nets(self) -> tuple[str, str]:
        return (
            self.input_net or f"{self.net}__{self.name}_in",
            self.output_net or f"{self.net}__{self.name}_out",
        )


def _valid_name(value: object) -> bool:
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def insert_buffer_errors(edit: InsertBuffer) -> list[str]:
    """Why *edit* cannot be applied, or an empty list when it is valid."""
    errors = []
    for label, value in (
        ("name", edit.name),
        ("cell_master", edit.cell_master),
        ("net", edit.net),
        ("driver_pin", edit.driver_pin),
        ("input_pin", edit.input_pin),
        ("output_pin", edit.output_pin),
    ):
        if not _valid_name(value):
            errors.append(f"buffer insert {label} is not a valid name: {value!r}")
    for label, value in (("input_net", edit.nets[0]), ("output_net", edit.nets[1])):
        if not _valid_name(value):
            errors.append(f"buffer insert {label} is not a valid name: {value!r}")
    if edit.nets[0] == edit.nets[1]:
        errors.append("buffer insert input_net and output_net must differ")
    if edit.orient not in {"N", "S", "W", "E", "FN", "FS", "FW", "FE"}:
        errors.append(f"buffer insert orient is not a DEF orientation: {edit.orient!r}")
    return errors


def insert_buffer(ecc_module: ECCToolsModule, edit: InsertBuffer) -> list[str]:
    """Apply one buffer insertion; return the rewiring steps that ran.

    Raises :class:`EcoPlanError` before touching the design when the plan is
    invalid or its net does not carry the declared driver pin, and
    :class:`EcoApplyError` when a native call refuses mid-edit (the returned
    message lists the calls that already ran).
    """
    errors = insert_buffer_errors(edit)
    if errors:
        raise EcoPlanError("; ".join(errors))
    pins = ecc_module.net_pin_names(edit.net)
    if not pins:
        raise EcoPlanError(f"buffer insert net has no pins: {edit.net}")
    if edit.driver_pin not in pins:
        raise EcoPlanError(f"buffer insert driver pin {edit.driver_pin!r} is not on net {edit.net}")
    input_net, output_net = edit.nets
    if input_net in (edit.net,) or output_net in (edit.net,):
        raise EcoPlanError("buffer insert must cut the net into two new nets")

    applied: list[str] = []
    calls: list[tuple[str, tuple, dict]] = [
        ("create_net", (input_net,), {}),
        ("create_net", (output_net,), {}),
        (
            "create_inst",
            (edit.name, edit.cell_master, edit.x, edit.y, edit.orient),
            {"status": "PLACED"},
        ),
        ("connect_pin_to_net", (*_split_pin(edit.driver_pin), input_net), {}),
        ("connect_pin_to_net", (edit.name, edit.input_pin, input_net), {}),
        ("connect_pin_to_net", (edit.name, edit.output_pin, output_net), {}),
        *[
            ("connect_pin_to_net", (*_split_pin(pin), output_net), {})
            for pin in pins
            if pin != edit.driver_pin
        ],
    ]
    for method, args, kwargs in calls:
        call = f"{method}({' '.join(str(arg) for arg in args)})"
        if not getattr(ecc_module, method)(*args, **kwargs):
            raise EcoApplyError(f"ECO stopped at {call}; applied: {', '.join(applied) or 'none'}")
        applied.append(call)
    return applied


def _split_pin(pin: str) -> tuple[str, str]:
    """``inst/pin`` or ``PIN/pin`` into its instance and pin names."""
    inst, _, pin_name = pin.partition("/")
    return inst, pin_name


__all__ = [
    "EcoApplyError",
    "EcoPlanError",
    "InsertBuffer",
    "insert_buffer",
    "insert_buffer_errors",
]
