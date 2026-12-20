"""LayoutEditPatch v1 syntax, canonical DBU history and Tcl serialization."""

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise

from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError

DOMAINS = {"post_floorplan": {"pdn"}, "routing": {"pdn", "net"}, "filler": {"pdn", "net"}}
# Required and optional fields after op and domain.
FIELDS = {
    "add_wire": ("net layer points", "width net_use shape status"),
    "move_wire": ("target", "dx dy new_points"),
    "resize_wire": ("target", "new_points new_width new_bbox"),
    "remove_wire": ("target", ""),
    "add_via": ("net at", "via_master from_layer to_layer net_use rows cols status"),
    "move_via": ("target", "dx dy at"),
    "remove_via": ("target", ""),
    "set_status": ("target status", ""),
}
COORDS = {"dx", "dy", "width", "new_width", "bbox", "new_bbox", "points", "new_points", "at"}


def check_step(step):
    if step not in DOMAINS:
        raise WorkspaceLifecycleError(
            "step_not_editable_with_edit",
            f"{step} is not editable. Use ecc macro for macro placement or choose "
            "post_floorplan, routing or filler for ecc edit.",
        )


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate_patch(patch, step):
    check_step(step)
    require(isinstance(patch, dict), "Patch must be an object")
    require(
        type(patch.get("schema_version")) is int and patch["schema_version"] == 1,
        "schema_version must be integer 1",
    )
    require(patch.get("step", step) == step, "Patch step differs from --step")
    units = patch.get("units")
    require(units in ("dbu", "um"), "units must be dbu or um")
    if "dbu_per_micron" in patch:
        require(
            type(patch["dbu_per_micron"]) is int and patch["dbu_per_micron"] > 0,
            "dbu_per_micron must be a positive integer",
        )
    require(isinstance(patch.get("ops"), list), "ops must be an array")
    for index, op in enumerate(patch["ops"]):
        try:
            _validate_op(op, step, units)
        except ValueError as exc:
            raise ValueError(f"ops[{index}]: {exc}") from exc
    return {**patch, "step": step}


def _validate_op(op, step, units):
    require(isinstance(op, dict), "operation must be an object")
    name, domain = op.get("op"), op.get("domain")
    require(isinstance(name, str) and name in FIELDS, f"Unknown operation {name}")
    require(domain in ("net", "pdn"), "domain must be pdn or net")
    if domain not in DOMAINS[step]:
        raise WorkspaceLifecycleError("domain_not_allowed_for_step", f"{step} cannot edit {domain}")
    required, optional = (set(keys.split()) for keys in FIELDS[name])
    require(required <= op.keys(), f"{name} requires {', '.join(sorted(required))}")
    require(op.keys() <= required | optional | {"op", "domain"}, f"Unexpected field in {name}")
    target = op.get("target", {})
    if "target" in op:
        require(
            isinstance(target, dict) and ("net" in target or "shape_id" in target),
            "target must contain net or shape_id",
        )
        require(target.keys() <= {"net", "shape_id", "bbox", "layer"}, "Unknown target field")
    fields = {**op, **target}
    for key in fields.keys() & {"net", "layer", "via_master", "from_layer", "to_layer"}:
        require(isinstance(fields[key], str) and fields[key].strip(), f"{key} requires a name")
    for key in fields.keys() & {"rows", "cols"}:
        require(type(fields[key]) is int and fields[key] >= 1, f"{key} must be a positive integer")
    if "shape_id" in target:
        require(
            type(target["shape_id"]) is int and 0 <= target["shape_id"] < 2**64, "Invalid shape_id"
        )
    if "status" in op:
        require(op["status"] in ("fixed", "routed", "cover"), "Invalid status")
    if "shape" in op:
        require(
            domain == "pdn"
            and op["shape"]
            in [
                "stripe",
                "ring",
                "followpin",
                "blockwire",
                "corewire",
                "iowire",
                "padring",
                "blockring",
                "fillwire",
            ],
            "Invalid PDN shape",
        )
    if "net_use" in op:
        uses = ("power", "ground") if domain == "pdn" else ("power", "ground", "signal", "clock")
        require(op["net_use"] in uses, "Invalid net_use")
    if name == "add_via":
        require(
            ("from_layer" in op) == ("to_layer" in op)
            and ("via_master" in op or "from_layer" in op),
            "add_via requires via_master or from_layer and to_layer",
        )
    if name in ("move_via", "move_wire"):
        absolute = "at" if name == "move_via" else "new_points"
        require(
            ("dx" in op) == ("dy" in op) and (("dx" in op) != (absolute in op)),
            f"Specify dx and dy or {absolute}",
        )
    if name == "resize_wire":
        require(optional & op.keys(), "Specify new_bbox, new_width or new_points")
        require(
            "new_bbox" not in op or not ({"new_width", "new_points"} & op.keys()),
            "new_bbox cannot be combined with new_width or new_points",
        )
        if domain == "net" and "new_width" in op:
            raise WorkspaceLifecycleError(
                "regular_wire_custom_width_unsupported", "Regular wires use the layer width"
            )
    for key in fields.keys() & COORDS:
        _validate_coords(key, fields[key], units)


def _validate_coords(key, value, units):
    if key in ("points", "new_points"):
        require(isinstance(value, list) and len(value) >= 2, f"{key} requires at least two points")
        require(key == "points" or len(value) == 2, "new_points requires two points")
        for p in value:
            _validate_coords("at", p, units)
        for a, b in pairwise(value):
            require(
                (a[0] == b[0]) != (a[1] == b[1]), "Wire segments must be orthogonal and nonzero"
            )
        return
    if key in ("at", "bbox", "new_bbox"):
        size = 2 if key == "at" else 4
        require(
            isinstance(value, list) and len(value) == size, f"{key} requires {size} coordinates"
        )
        for v in value:
            _validate_coords("dx", v, units)
        if size == 4:
            require(value[0] <= value[2] and value[1] <= value[3], "Invalid bounding box")
        return
    require(
        type(value) is int or (units == "um" and type(value) is float and math.isfinite(value)),
        f"Invalid {units} coordinate for {key}",
    )
    if key in ("width", "new_width"):
        require(value > 0, "Width must be positive")


def canonical_patch(patch, dbu):
    def convert(value):
        if isinstance(value, list):
            return [convert(item) for item in value]
        return int((Decimal(str(value)) * dbu).to_integral_value(rounding=ROUND_HALF_UP))

    def fields(obj):
        return {
            k: (fields(v) if k == "target" else convert(v) if k in COORDS else v)
            for k, v in obj.items()
        }

    ops = patch["ops"] if patch["units"] == "dbu" else [fields(op) for op in patch["ops"]]
    return {
        "schema_version": 1,
        "step": patch["step"],
        "units": "dbu",
        "dbu_per_micron": dbu,
        "ops": ops,
    }


def _tcl_word(value):
    if re.fullmatch(r"[a-zA-Z0-9_=.,+:/-]+", value):
        return value
    return (
        '"'
        + re.sub(r'([\\$"\[\]])', r"\\\1", value).replace("\n", "\\n").replace("\r", "\\r")
        + '"'
    )


def render_tcl(patch):
    step = patch["step"]
    lines = [f"# {step} layout edits ({len(patch['ops'])} operations)"]
    for op in patch["ops"]:
        words = [
            "exec",
            "ecc",
            "edit",
            op["domain"],
            op["op"].replace("_", "-"),
            "--step",
            step,
            "--units",
            patch["units"],
        ]
        fields = {**op, **op.get("target", {})}
        for key in sorted(fields.keys() - {"domain", "op", "target"}):
            value = fields[key]
            if key in {"points", "new_points"}:
                value = " ".join(",".join(map(str, point)) for point in value)
            elif isinstance(value, list):
                value = ",".join(map(str, value))
            option = "--" + key.replace("_", "-")
            # One Tcl exec argument prevents a net name from becoming a
            # redirection or pipeline token.
            words.append(_tcl_word(f"{option}={value}"))
        lines.append(" ".join(words))
    return "\n".join(lines) + "\n"
