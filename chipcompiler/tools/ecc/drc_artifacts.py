"""Translation between iDRC output and ECC's DRC feature schema."""

from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.utility import JsonReadError, json_read_strict, json_write
from chipcompiler.utility.compressed_io import compress_file_atomic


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
    body = {"number": number, "distribution": distribution}
    sample = drc.get("sample_violation")
    if isinstance(sample, dict) and {"rule", "layer", "x", "y"} <= sample.keys():
        body["sample_violation"] = sample
    return {"drc": body}


def discard_drc_outputs(step: EccStep) -> None:
    if step.feature.step:
        for name in ("drc_violations.json.gz", "drc_violations.json", "drc.step.json"):
            step.feature.step.with_name(name).unlink(missing_ok=True)
    directory = step.data.steps.get(StepEnum.DRC.value)
    if directory:
        for name in ("drc_summary.json", "violation_map.json"):
            (Path(directory) / name).unlink(missing_ok=True)


def _publish(feature: Path, source: Path, summary: dict) -> bool:
    archived = source.is_file()
    if archived:
        compress_file_atomic(source, feature.with_name("drc_violations.json.gz"))
        summary["detail_artifact"] = "feature/drc_violations.json.gz"
    if not json_write(feature, summary, indent=2):
        return False
    if archived:
        source.unlink(missing_ok=True)
    return True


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
            return _publish(Path(feature_path), Path(data_dir) / "violation_map.json", summary)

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

    body = {"number": len(violations), "distribution": distribution}
    if violations:
        first = violations[0]
        x, y, _, _, layer_name = first["shape"][:5]
        body["sample_violation"] = {"rule": first["type"], "layer": layer_name, "x": x, "y": y}
    return _publish(Path(feature_path), violation_map_path, {"drc": body})
