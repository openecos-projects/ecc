"""Translation between iDRC output and ECC's DRC feature schema."""

from importlib import import_module
from pathlib import Path

from chipcompiler.data import EccStep, StepEnum
from chipcompiler.utility import JsonReadError, json_read_strict, json_write
from chipcompiler.utility.compressed_io import compress_file_atomic


def _read_violations(step: EccStep) -> list[dict] | None:
    data_dir = (step.data.steps or {}).get(StepEnum.DRC.value)
    if data_dir is None:
        return None

    try:
        violations = json_read_strict(Path(data_dir) / "violation_map.json")
    except (OSError, JsonReadError):
        return None
    if not isinstance(violations, list):
        return None

    for violation in violations:
        if not isinstance(violation, dict):
            return None
        violation_type = violation.get("type")
        shape = violation.get("shape")
        nets = violation.get("net")
        if (
            not isinstance(violation_type, str)
            or not violation_type
            or not isinstance(shape, list)
            or len(shape) < 5
            or not isinstance(shape[4], str)
            or not shape[4]
            or any(type(coord) is not int for coord in shape[:4])
            or (
                nets is not None
                and (not isinstance(nets, list) or any(not isinstance(net, str) for net in nets))
            )
            or type(violation.get("required_size", 0)) is not int
            or type(violation.get("is_routing", True)) is not bool
        ):
            return None
    return violations


def populate_drc_pack(step: EccStep, ecc_module) -> list[dict] | None:
    database = ecc_module.eccdb_database
    if database is None:
        return None
    violations = _read_violations(step)
    if violations is None:
        return None

    rect = import_module("ecc_tools_bin.ecc_py").eccdb.Rect
    # find_net_id returns a packed entity ID. DRC needs the dense table order,
    # including slots for special nets.
    net_indices = (
        {net["name"]: index for index, net in enumerate(database.netlist.nets())}
        if any(violation.get("net") for violation in violations)
        else {}
    )
    rows = [
        {
            "bounds": rect(*violation["shape"][:4]),
            "type": violation["type"],
            "layer": violation.get("layer", violation["shape"][4]),
            "net_indices": [
                net_indices[name] for name in (violation.get("net") or ()) if name in net_indices
            ],
            "required_size": violation.get("required_size", 0),
            "is_routing": violation.get("is_routing", True),
        }
        for violation in violations
    ]

    if rows:
        packs = database.packs
        packs.clear_drc_violations()
        for row in rows:
            packs.add_drc_violation(**row)
    else:
        ecc_module.record_clean_drc_pack()
    return violations


def save_drc_feature(step: EccStep, violations: list[dict] | None = None) -> bool:
    feature_path = step.feature.step
    if feature_path is None:
        return False
    if violations is None:
        violations = _read_violations(step)
    if violations is None:
        return False

    distribution = {}
    for violation in violations:
        violation_type = violation["type"]
        shape = violation["shape"]
        layers = distribution.setdefault(violation_type, {"layers": {}})["layers"]
        layer = layers.setdefault(shape[4], {"number": 0})
        layer["number"] += 1

    body = {"number": len(violations), "distribution": distribution}
    if violations:
        first = violations[0]
        x, y, _, _, layer_name = first["shape"][:5]
        body["sample_violation"] = {"rule": first["type"], "layer": layer_name, "x": x, "y": y}
    return _publish(Path(feature_path), violation_map_path, {"drc": body})
