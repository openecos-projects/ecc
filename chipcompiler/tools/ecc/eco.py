"""Declarative post-route buffer insertion applied through the ECC module.

An ECO plan names the buffer to insert and the net to cut. The application
validates the whole plan before it touches the design, then rewires one pin
at a time through the idb ECO primitives (``connect_pin_to_net`` moves a pin
off its old net). If a native call refuses or raises, cleanup tries to restore
the moved pins and remove the new instance and nets. Retry on the same design
only after a complete rollback: a refusal that rolled back fully raises
``EcoApplyError``, and one that left work undone raises
``EcoRollbackIncomplete`` with those steps on ``.undone``.

The engine is the building block for a future ECO flow step and CLI surface;
it deliberately owns no flow state.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from chipcompiler.tools.ecc.module import ECCToolsModule

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$./\[\]]*$")


class EcoPlanError(ValueError):
    """The declared ECO edit is invalid; nothing was applied."""


class EcoApplyError(RuntimeError):
    """An ECO edit stopped partway; the applied calls are listed.

    Unless the rollback was incomplete, the design is back where it started
    and the edit can be corrected and retried against it.
    """


class EcoRollbackIncomplete(EcoApplyError):
    """An ECO edit stopped and its rollback could not undo everything.

    The design is left partially edited: :attr:`undone` lists the steps that
    did not happen, so a known-good design must be reloaded before the edit is
    retried. A subclass of :class:`EcoApplyError`, so existing handlers keep
    working; catch this type to tell the two outcomes apart without reading
    the message.
    """

    def __init__(self, message: str, undone: list[str]):
        super().__init__(message)
        self.undone = tuple(undone)


@dataclass(frozen=True)
class InsertBuffer:
    """One buffer inserted into a net: the driver feeds the buffer input, every
    load moves to the buffer output."""

    name: str
    cell_master: str
    net: str
    #: ``inst/pin`` or ``PIN/pin``: the pin that drives the cut net.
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
    if _native_pin(edit.input_pin) == _native_pin(edit.output_pin):
        errors.append("buffer insert input_pin and output_pin must differ")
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
    invalid, names an object that already exists or does not match how the
    design actually drives the cut net. After a successful rollback, a refusal
    raises :class:`EcoApplyError` and a binding exception is re-raised. An
    incomplete rollback raises :class:`EcoRollbackIncomplete` with the
    outstanding steps on :attr:`~EcoRollbackIncomplete.undone` and the
    original failure as its cause; reload a known-good design before retrying.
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
    if input_net == edit.net or output_net == edit.net:
        raise EcoPlanError("buffer insert must cut the net into two new nets")
    verdict = ecc_module.validate_buffer_insert(_buffer_action(edit, pins), edit.name, *edit.nets)
    if not verdict["ok"]:
        raise EcoPlanError(
            f"buffer insert {edit.name} on net {edit.net} [{verdict['code']}]: {verdict['reason']}"
        )

    applied: list[str] = []
    moved: list[tuple[str, str]] = []
    created_nets: list[str] = []
    created_inst = False

    def undo() -> list[str]:
        """Return the design to its pre-edit state.

        Every native call is checked, and a refusal and a raise are the same
        outcome for cleanup: the step did not happen. Steps keep going so the
        rest of the edit is still removed, and what could not be done is
        returned. A created net still holding a pin is left alone rather than
        deleted under the pin whose restore just failed.
        """
        undone: list[str] = []

        def attempt(step: str, call: Callable[[], bool]) -> None:
            try:
                if not call():
                    undone.append(f"{step} was refused")
            except BaseException as error:
                undone.append(f"{step} raised {error}")

        for inst_name, pin_name in reversed(moved):
            attempt(
                f"restore {inst_name}/{pin_name} to {edit.net}",
                lambda i=inst_name, p=pin_name: ecc_module.connect_pin_to_net(i, p, edit.net),
            )
        if created_inst:
            attempt(
                f"delete instance {edit.name}",
                lambda: ecc_module.delete_inst(edit.name),
            )
        for net_name in reversed(created_nets):
            if _net_carries_pins(ecc_module, net_name):
                undone.append(f"keep net {net_name}: it still carries pins")
                continue
            attempt(f"delete net {net_name}", lambda n=net_name: ecc_module.delete_net(n))
        return undone

    def undo_or_report(label: str, failure: BaseException) -> None:
        """Run the cleanup shared by every failed call.

        Returns only once the design is back where it started, so the caller
        raises the failure it already holds. Steps the cleanup could not undo
        are reported in place of a silently half-reverted design, chained from
        the failure that started it.
        """
        undone = undo()
        if undone:
            raise EcoRollbackIncomplete(
                f"ECO stopped at {label}; cleanup left undone: {'; '.join(undone)}; "
                f"applied: {', '.join(applied) or 'none'}; "
                "reload a known-good design before retrying",
                undone,
            ) from failure

    def run(method: str, *args: object, **kwargs: object) -> None:
        label = f"{method}({' '.join(str(arg) for arg in args)})"
        try:
            accepted = getattr(ecc_module, method)(*args, **kwargs)
        except BaseException as failure:
            # A binding that raises strands the same partial edit as one that
            # returns False, so both go through the same cleanup, and the
            # original failure stays what the caller sees.
            undo_or_report(label, failure)
            raise
        if not accepted:
            failure = EcoApplyError(
                f"ECO stopped at {label}; applied: {', '.join(applied) or 'none'}"
            )
            undo_or_report(label, failure)
            raise failure
        applied.append(label)

    run("create_net", input_net)
    created_nets.append(input_net)
    run("create_net", output_net)
    created_nets.append(output_net)
    run("create_inst", edit.name, edit.cell_master, edit.x, edit.y, edit.orient, status="PLACED")
    created_inst = True
    driver = _split_pin(edit.driver_pin)
    run("connect_pin_to_net", *driver, input_net)
    moved.append(driver)
    run("connect_pin_to_net", edit.name, _native_pin(edit.input_pin), input_net)
    run("connect_pin_to_net", edit.name, _native_pin(edit.output_pin), output_net)
    for pin in pins:
        if pin == edit.driver_pin:
            continue
        load = _split_pin(pin)
        run("connect_pin_to_net", *load, output_net)
        moved.append(load)
    return applied


def _buffer_action(edit: InsertBuffer, pins: list[str]) -> dict:
    """The native buffer action declaring *edit*, in native pin syntax."""
    return {
        "action_kind": "buffer_insert",
        "net_name": edit.net,
        "driver_pin_name": _native_pin(edit.driver_pin),
        "downstream_pin_names": [_native_pin(pin) for pin in pins if pin != edit.driver_pin],
        "buffer_master_name": edit.cell_master,
        # Declared so the native preflight can resolve both pins against the
        # master instead of trusting the caller's spelling at wire time.
        "buffer_input_pin_name": _native_pin(edit.input_pin),
        "buffer_output_pin_name": _native_pin(edit.output_pin),
        "candidate_location_x_dbu": edit.x,
        "candidate_location_y_dbu": edit.y,
    }


def _native_pin(pin: str) -> str:
    """``PIN/pin`` (an IO pin) as native actions spell it: the bare pin name."""
    return pin.removeprefix("PIN/")


def _split_pin(pin: str) -> tuple[str, str]:
    """``inst/pin`` or ``PIN/pin`` into its instance and pin names.

    The split happens at the last separator: instance names may themselves
    contain ``/`` when they are hierarchical.
    """
    inst_name, _, pin_name = pin.rpartition("/")
    return inst_name, pin_name


def _net_carries_pins(ecc_module: ECCToolsModule, net_name: str) -> bool:
    """Whether *net_name* still holds a pin that has to keep its connection.

    Asked of the design rather than of our own bookkeeping, so it also covers a
    buffer whose instance survived the cleanup. When the query itself fails the
    answer is "yes": deleting a net we could not inspect risks taking the only
    connection of a pin we failed to restore.
    """
    try:
        return bool(ecc_module.net_pin_names(net_name))
    except BaseException:
        return True


__all__ = [
    "EcoApplyError",
    "EcoPlanError",
    "EcoRollbackIncomplete",
    "InsertBuffer",
    "insert_buffer",
    "insert_buffer_errors",
]
