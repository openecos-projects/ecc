"""Declarative post-route buffer insertion applied through the ECC module.

An ECO plan names the buffer to insert and the net to cut. The application
validates the whole plan before it touches the design, then rewires one pin
at a time through the idb ECO primitives (``connect_pin_to_net`` moves a pin
off its old net), so the netlist after the edit is the declared one. When a
native call refuses mid-edit the partial edit is undone -- moved pins return
to the cut net and the created nets and instance are removed -- so a failed
edit leaves the design as it was and can be retried.

The engine is the building block for a future ECO flow step and CLI surface;
it deliberately owns no flow state.
"""

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

from chipcompiler.tools.ecc.module import ECCToolsModule

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$./\[\]]*$")

#: The one native preflight reason a name probe must get to prove the net it
#: retargets does not exist yet; anything else means the name is taken.
_NO_SOURCE_NET = "source net does not exist"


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
    design actually drives the cut net, and :class:`EcoApplyError` when a
    native call refuses mid-edit (the partial edit is undone and the returned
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
    if input_net == edit.net or output_net == edit.net:
        raise EcoPlanError("buffer insert must cut the net into two new nets")
    if ecc_module.idb_get(inst_name=edit.name, file_name=os.devnull):
        raise EcoPlanError(f"buffer insert name already exists: {edit.name}")
    _preflight(ecc_module, edit, pins, input_net, output_net)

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
            raise EcoApplyError(
                f"ECO stopped at {label}; cleanup left undone: {'; '.join(undone)}; "
                f"applied: {', '.join(applied) or 'none'}"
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


def _preflight(
    ecc_module: ECCToolsModule,
    edit: InsertBuffer,
    pins: list[str],
    input_net: str,
    output_net: str,
) -> None:
    """Ask the native buffer preflight about *edit* without mutating anything.

    ``apply_buffer_actions`` is the only surface that knows which pin really
    drives a net, what makes a legal buffer master and which net names exist,
    so validation is one batch built to be refused in full: the two name probes
    retarget the edit's action at the new net names -- its pins belong to the
    cut net, so the probes cannot pass, and a probe refused for any reason but
    ``source net does not exist`` proves the name is taken -- while the
    sentinel is never a ``buffer_insert``. The all-or-nothing batch leaves the
    database unchanged and the rejection reasons give the native verdict on
    every part of the plan.
    """
    action = _buffer_action(edit, pins)
    actions = [
        {**action, "net_name": input_net},
        {**action, "net_name": output_net},
        action,
        {"action_kind": "preflight_only"},
    ]
    summary = ecc_module.pydb(
        ecc_module.get_dmInst_ptr(), 2, 2, 0, 0, timing_model_only=True
    ).apply_buffer_actions(actions, _action_digest(actions))
    rejected = {item["index"]: item["reason"] for item in summary.get("rejected_actions", [])}
    if 3 not in rejected:
        raise EcoPlanError(
            f"buffer insert {edit.name} on net {edit.net}: {summary.get('message', '')}"
        )
    if 2 in rejected:
        raise EcoPlanError(f"buffer insert {edit.name} on net {edit.net}: {rejected[2]}")
    for index, label, net_name in ((0, "input_net", input_net), (1, "output_net", output_net)):
        if rejected.get(index) != _NO_SOURCE_NET:
            raise EcoPlanError(f"buffer insert {label} already exists: {net_name}")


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
        # Segment-tree metadata the preflight does not consult.
        "segment_tree_depth": -1,
        "segment_parent_node_id": -1,
        "segment_child_node_id": -1,
        "segment_split_ratio": 0.0,
    }


def _action_digest(actions: list[dict]) -> str:
    """The digest ``apply_buffer_actions`` expects for *actions*."""
    payload = json.dumps(actions, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
    "InsertBuffer",
    "insert_buffer",
    "insert_buffer_errors",
]
