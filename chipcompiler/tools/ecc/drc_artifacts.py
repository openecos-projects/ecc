"""Translation between iDRC output and ECC's DRC feature schema."""

from pathlib import Path

from chipcompiler.data import EccStep, StepEnum
from chipcompiler.utility import JsonReadError, json_read_strict, json_write


def _valid_drc_summary(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    drc = payload.get("drc")
    if not isinstance(drc, dict):
        return None
    number = drc.get("number")
    distribution = drc.get("distribution")
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or number < 0
        or not isinstance(distribution, dict)
    ):
        return None
    for rule_name, rule_body in distribution.items():
        if not isinstance(rule_name, str) or not rule_name or not isinstance(rule_body, dict):
            return None
        layers = rule_body.get("layers")
        if not isinstance(layers, dict):
            return None
        for layer_name, layer_body in layers.items():
            if (
                not isinstance(layer_name, str)
                or not layer_name
                or not isinstance(layer_body, dict)
            ):
                return None
            count = layer_body.get("number")
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                return None
    return {"drc": {"number": number, "distribution": distribution}}


def save_drc_feature(step: EccStep) -> bool:
    data_dir = (step.data.steps or {}).get(StepEnum.DRC.value)
    feature_path = step.feature.step
    if data_dir is None or feature_path is None:
        return False

    # Prefer C++-emitted O(rules * layers) summary so huge violation_map.json
    # files do not need to be deserialized into Python memory just to count.
    summary_path = Path(data_dir) / "drc_summary.json"
    if summary_path.is_file():
        try:
            summary = _valid_drc_summary(json_read_strict(summary_path))
        except (OSError, JsonReadError):
            summary = None
        if summary is not None:
            return json_write(feature_path, summary, indent=2)

    violation_map_path = Path(data_dir) / "violation_map.json"
    try:
        violations = json_read_strict(violation_map_path)
    except (OSError, JsonReadError):
        return False
    if not isinstance(violations, list):
        return False

    distribution = {}
    for violation in violations:
        if not isinstance(violation, dict):
            return False
        violation_type = violation.get("type")
        shape = violation.get("shape")
        if (
            not isinstance(violation_type, str)
            or not violation_type
            or not isinstance(shape, list)
            or len(shape) < 5
            or not isinstance(shape[4], str)
            or not shape[4]
        ):
            return False

        layers = distribution.setdefault(violation_type, {"layers": {}})["layers"]
        layer = layers.setdefault(shape[4], {"number": 0})
        layer["number"] += 1

    return json_write(
        feature_path,
        {"drc": {"number": len(violations), "distribution": distribution}},
        indent=2,
    )
