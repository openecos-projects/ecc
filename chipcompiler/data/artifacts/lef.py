"""Delivery semantics for the rectangular LEF abstracts emitted by Harden."""

from pathlib import Path

from chipcompiler.utility.json import json_read_object


def delivery_kind(floorplan: Path | None) -> str:
    """Identify the intended use of the Harden LEF from the resolved floorplan."""
    if (
        floorplan
        and Path(floorplan).is_file()
        and json_read_object(floorplan).get_obj("io_placer").get("mode") == "io_cell"
    ):
        return "chip_top_padring"
    return "hierarchical_macro"


def unroutable_signal_pins(lef: Path) -> list[str]:
    """Require a positive-area rectangle on a layer inside a signal PIN's PORT."""
    missing = []
    pin = None
    in_port = layer = valid = supply = False
    with lef.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            match line.partition("#")[0].strip().rstrip(";").split():
                case ["PIN", name]:
                    pin = name
                    in_port = layer = valid = supply = False
                case ["USE", "POWER" | "GROUND"]:
                    supply = True
                case ["PORT"]:
                    in_port, layer = True, False
                case ["LAYER", _, *_] if in_port:
                    layer = True
                case ["RECT", x1, y1, x2, y2] if layer:
                    try:
                        valid |= float(x1) < float(x2) and float(y1) < float(y2)
                    except ValueError:
                        continue
                case ["END"]:
                    in_port = layer = False
                case ["END", name] if name == pin:
                    if not supply and not valid:
                        missing.append(name)
                    pin = None
    return missing
