"""Bounded QoR report facts embedded in an Engineering Snapshot."""

from typing import Any

from chipcompiler.analysis.qor.models import SCORING_ENGINE, SUPPORTED_SCORING_ENGINES
from chipcompiler.analysis.qor.schema import (
    CONFIDENCES,
    DIMENSION_KEYS,
    DIMENSION_STATES,
    EVIDENCE_STATES,
    FEASIBILITY_STATUSES,
    GATE_STATES,
    SCALAR_STATUSES,
    TIERS,
)
from chipcompiler.utility import JsonObject, finite_number

QOR_SNAPSHOT_EXTENSION_SCHEMA_VERSION = 1
_MAX_DIAGNOSES = 64
_MAX_INTERVENTIONS = 4
_MAX_ARTIFACT_IDS = 512
_MAX_TEXT = 512
#: Feature ids per QoR dimension (projection and validation).
_MAX_DIMENSION_FEATURE_IDS = 32
#: Feasibility gates per report (projection and validation).
_MAX_FEASIBILITY_GATES = 32
#: Metrics per feasibility gate (projection and validation).
_MAX_GATE_METRICS = 32
#: Trigger features per diagnosis (projection and validation).
_MAX_TRIGGER_FEATURES = 32


def build_qor_snapshot_extension(analysis: Any, artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    """Project the report into bounded, path-free committed QoR facts."""
    report = analysis.to_dict() if hasattr(analysis, "to_dict") else analysis
    if not isinstance(report, dict):
        raise ValueError("QoR analysis is not an object")

    dimensions = {}
    for key, dimension in report.get("qor_record", {}).items():
        if not isinstance(key, str) or not isinstance(dimension, dict):
            continue
        features = dimension.get("features", [])
        dimensions[key] = {
            "value": finite_number(dimension.get("value")),
            "state": _text(dimension.get("state"), "UNKNOWN"),
            "featureIds": [
                feature["feature_id"]
                for feature in features[:_MAX_DIMENSION_FEATURE_IDS]
                if isinstance(feature, dict) and isinstance(feature.get("feature_id"), str)
            ],
        }

    feasibility = JsonObject(report.get("feasibility"))
    gates = []
    for gate in feasibility.get("gates", []):
        if not isinstance(gate, dict) or not isinstance(gate.get("id"), str):
            continue
        gates.append(
            {
                "id": gate["id"],
                "stage": _text(gate.get("stage")),
                "state": _text(gate.get("state"), "unavailable"),
                "blocksTapeout": bool(gate.get("blocks_tapeout")),
                "metrics": [
                    metric
                    for metric in gate.get("metrics", [])[:_MAX_GATE_METRICS]
                    if isinstance(metric, str)
                ],
                "availability": JsonObject(gate).get_str("availability", None),
            }
        )

    summary = JsonObject(report.get("scalar_summary"))
    evidence = JsonObject(report.get("evidence"))
    inflation = JsonObject(report.get("inflation"))
    power = JsonObject(report.get("power"))

    optional = {}
    preset = report.get("calibration_preset")
    if isinstance(preset, str) and preset.strip():
        optional["calibrationPreset"] = _text(preset)
    interim = report.get("interim_summary")
    if isinstance(interim, dict):
        optional["interimScore"] = finite_number(interim.get("score"))
        optional["interimStatus"] = _text(interim.get("status"), "NOT_RATED")
    engine = report.get("scoring_engine")
    return {
        **optional,
        "schemaVersion": QOR_SNAPSHOT_EXTENSION_SCHEMA_VERSION,
        "scoringEngine": engine if engine in SUPPORTED_SCORING_ENGINES else SCORING_ENGINE,
        "status": "available",
        "score": finite_number(summary.get("score")),
        "scalarStatus": _text(summary.get("status"), "NOT_RATED"),
        "profile": _text(summary.get("profile"), "balanced"),
        "qphys": dimensions,
        "feasibility": {
            "status": _text(feasibility.get("status"), "UNKNOWN"),
            "gates": gates[:_MAX_FEASIBILITY_GATES],
        },
        "evidence": {
            "index": finite_number(evidence.get("index")),
            "state": _text(evidence.get("state"), "NOT_VERIFIED"),
            "integrity": finite_number(evidence.get("integrity")),
            "coverage": finite_number(evidence.get("coverage")),
            "consistency": finite_number(evidence.get("consistency")),
        },
        "diagnoses": [_diagnosis(item) for item in report.get("diagnoses", [])[:_MAX_DIAGNOSES]],
        "inflation": {
            "iPlace": finite_number(inflation.get("i_place")),
            "iRoute": finite_number(inflation.get("i_route")),
            "iTotal": finite_number(inflation.get("i_total")),
            "congestionSeverity": finite_number(inflation.get("congestion_severity")),
            "compatibilityStatus": _text(inflation.get("compatibility_status")),
        },
        "power": {
            "totalUw": finite_number(power.get("total_uw")),
            "budgetUw": finite_number(power.get("budget_uw")),
            "sourceKind": power.get_str("source_kind", None),
            "corner": power.get_str("corner", None),
        },
        "artifactIds": _artifact_ids(artifacts),
    }


def unavailable_qor_snapshot_extension(reason: str) -> dict[str, Any]:
    """Return an explicit unavailable extension without inventing QoR values."""
    return {
        "schemaVersion": QOR_SNAPSHOT_EXTENSION_SCHEMA_VERSION,
        "scoringEngine": SCORING_ENGINE,
        "status": "unavailable",
        "reason": _text(reason, "QoR analysis unavailable"),
        "score": None,
        "scalarStatus": "NOT_RATED",
        "profile": "balanced",
        "qphys": {},
        "feasibility": {"status": "UNKNOWN", "gates": []},
        "evidence": {
            "index": None,
            "state": "NOT_VERIFIED",
            "integrity": None,
            "coverage": None,
            "consistency": None,
        },
        "diagnoses": [],
        "inflation": {
            "iPlace": None,
            "iRoute": None,
            "iTotal": None,
            "congestionSeverity": None,
            "compatibilityStatus": "UNAVAILABLE",
        },
        "power": {"totalUw": None, "budgetUw": None, "sourceKind": None, "corner": None},
        "artifactIds": [],
    }


def validate_qor_snapshot_extension(value: object) -> bool:
    """Validate the bounded, path-free QoR extension fail-closed."""
    if not isinstance(value, dict):
        return False
    value = JsonObject(value)
    status = value.get("status")
    required = {
        "schemaVersion",
        "scoringEngine",
        "status",
        "score",
        "scalarStatus",
        "profile",
        "qphys",
        "feasibility",
        "evidence",
        "diagnoses",
        "inflation",
        "power",
        "artifactIds",
    }
    if status == "unavailable":
        required.add("reason")
    optional = (
        {"interimScore", "interimStatus", "calibrationPreset"} if status == "available" else set()
    )
    if (
        not required <= set(value) <= required | optional
        or (
            "interimScore" in value
            and not _bounded_number(value["interimScore"], 0, 100, nullable=True)
        )
        or ("interimStatus" in value and value["interimStatus"] not in SCALAR_STATUSES)
        or ("calibrationPreset" in value and not _bounded_text(value["calibrationPreset"]))
        or value.get("schemaVersion") != QOR_SNAPSHOT_EXTENSION_SCHEMA_VERSION
        or value.get("scoringEngine") not in SUPPORTED_SCORING_ENGINES
        or status not in {"available", "unavailable"}
        or not _bounded_text(
            value.get("profile"),
            values=("balanced", "timing_critical", "low_power", "area_optimized"),
        )
        or not _bounded_number(value.get("score"), 0, 100, nullable=True)
        or value.get("scalarStatus") not in SCALAR_STATUSES
    ):
        return False
    if status == "unavailable" and not _bounded_text(value.get("reason")):
        return False

    qphys = value.get("qphys")
    if not isinstance(qphys, dict) or len(qphys) > len(DIMENSION_KEYS):
        return False
    for key, dimension in qphys.items():
        if key not in DIMENSION_KEYS or not isinstance(dimension, dict):
            return False
        if set(dimension) != {"value", "state", "featureIds"}:
            return False
        if not _bounded_number(dimension["value"], 0, 100, nullable=True):
            return False
        if dimension["state"] not in DIMENSION_STATES or not _bounded_strings(
            dimension["featureIds"], _MAX_DIMENSION_FEATURE_IDS
        ):
            return False

    feasibility = value.get("feasibility")
    if not isinstance(feasibility, dict) or set(feasibility) != {"status", "gates"}:
        return False
    if (
        feasibility["status"] not in FEASIBILITY_STATUSES
        or not isinstance(feasibility["gates"], list)
        or len(feasibility["gates"]) > _MAX_FEASIBILITY_GATES
    ):
        return False
    for gate in feasibility["gates"]:
        if not isinstance(gate, dict) or set(gate) != {
            "id",
            "stage",
            "state",
            "blocksTapeout",
            "metrics",
            "availability",
        }:
            return False
        if (
            not _bounded_text(gate["id"])
            or not _bounded_text(gate["stage"])
            or gate["state"] not in GATE_STATES
            or not isinstance(gate["blocksTapeout"], bool)
            or not _bounded_strings(gate["metrics"], _MAX_GATE_METRICS)
            or not _bounded_text(gate["availability"], nullable=True)
        ):
            return False

    evidence = value.get("evidence")
    if not isinstance(evidence, dict) or set(evidence) != {
        "index",
        "state",
        "integrity",
        "coverage",
        "consistency",
    }:
        return False
    if (
        evidence["state"] not in EVIDENCE_STATES
        or not _bounded_number(evidence["index"], 0, 100, nullable=True)
        or not all(
            _bounded_number(evidence[field], 0, 1, nullable=True)
            for field in ("integrity", "coverage", "consistency")
        )
    ):
        return False

    diagnoses = value.get("diagnoses")
    if not isinstance(diagnoses, list) or len(diagnoses) > _MAX_DIAGNOSES:
        return False
    for diagnosis in diagnoses:
        if not isinstance(diagnosis, dict) or set(diagnosis) != {
            "diagnosisId",
            "state",
            "severity",
            "confidence",
            "triggerFeatures",
            "affectedDimensions",
            "interventions",
            "interventionConfidence",
            "validationRequired",
        }:
            return False
        if (
            not _bounded_text(diagnosis["diagnosisId"])
            or not _bounded_text(diagnosis["state"])
            or not _bounded_number(diagnosis["severity"], 0, 1, nullable=False)
            or diagnosis["confidence"] not in CONFIDENCES
            or not _bounded_strings(diagnosis["triggerFeatures"], _MAX_TRIGGER_FEATURES)
            or not _bounded_strings(diagnosis["affectedDimensions"], 16)
            or not isinstance(diagnosis["interventions"], list)
            or len(diagnosis["interventions"]) > _MAX_INTERVENTIONS
            or diagnosis["interventionConfidence"] not in CONFIDENCES
            or not _bounded_text(diagnosis["validationRequired"], nullable=True)
        ):
            return False
        for intervention in diagnosis["interventions"]:
            if not isinstance(intervention, dict) or set(intervention) != {
                "hypothesis",
                "tier",
                "confidence",
                "parameterKnob",
                "validationProcedure",
            }:
                return False
            if (
                not _bounded_text(intervention["hypothesis"])
                or intervention["tier"] not in TIERS
                or intervention["confidence"] not in CONFIDENCES
                or not _bounded_text(intervention["parameterKnob"], nullable=True)
                or not _bounded_text(intervention["validationProcedure"], nullable=True)
            ):
                return False

    inflation = value.get("inflation")
    if not isinstance(inflation, dict) or set(inflation) != {
        "iPlace",
        "iRoute",
        "iTotal",
        "congestionSeverity",
        "compatibilityStatus",
    }:
        return False
    if not all(
        _bounded_number(inflation[field], 0, None, nullable=True)
        for field in ("iPlace", "iRoute", "iTotal", "congestionSeverity")
    ) or inflation["compatibilityStatus"] not in {
        "EXACT_COMPATIBLE",
        "MAPPED_COMPATIBLE",
        "INCOMPATIBLE",
        "UNAVAILABLE",
    }:
        return False

    power = value.get("power")
    if not isinstance(power, dict) or set(power) != {"totalUw", "budgetUw", "sourceKind", "corner"}:
        return False
    if (
        not _bounded_number(power["totalUw"], 0, None, nullable=True)
        or not _bounded_number(power["budgetUw"], 0, None, nullable=True)
        or power["sourceKind"] not in {None, "signoff", "synthesis"}
        or not _bounded_text(power["corner"], nullable=True)
    ):
        return False

    return _bounded_strings(value["artifactIds"], _MAX_ARTIFACT_IDS)


def _bounded_number(
    value: object, low: float | None, high: float | None, *, nullable: bool
) -> bool:
    if value is None:
        return nullable
    number = finite_number(value)
    if number is None:
        return False
    return (low is None or number >= low) and (high is None or number <= high)


def _bounded_text(
    value: object, *, nullable: bool = False, values: tuple[str, ...] | None = None
) -> bool:
    if value is None:
        return nullable
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= _MAX_TEXT
        and (values is None or value in values)
    )


def _bounded_strings(value: object, maximum: int) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= maximum
        and all(_bounded_text(item) for item in value)
    )


def _diagnosis(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"diagnosisId": "unknown", "state": "UNKNOWN", "severity": None}
    value = JsonObject(value)
    interventions = []
    for item in value.get("interventions", [])[:_MAX_INTERVENTIONS]:
        if not isinstance(item, dict):
            continue
        interventions.append(
            {
                "hypothesis": _text(item.get("hypothesis")),
                "tier": _text(item.get("tier")),
                "confidence": _text(item.get("confidence"), "LOW"),
                "parameterKnob": JsonObject(item).get_str("parameter_knob", None),
                "validationProcedure": JsonObject(item).get_str("validation_procedure", None),
            }
        )
    return {
        "diagnosisId": _text(value.get("diagnosis_id"), "unknown"),
        "state": _text(value.get("state"), "UNKNOWN"),
        "severity": finite_number(value.get("severity")),
        "confidence": _text(value.get("diagnosis_confidence"), "LOW"),
        "triggerFeatures": [
            item
            for item in value.get("trigger_features", [])[:_MAX_TRIGGER_FEATURES]
            if isinstance(item, str)
        ],
        "affectedDimensions": [
            item for item in value.get("affected_dimensions", [])[:16] if isinstance(item, str)
        ],
        "interventions": interventions,
        "interventionConfidence": _text(value.get("intervention_confidence"), "LOW"),
        "validationRequired": JsonObject(value).get_str("validation_required", None),
    }


def _artifact_ids(artifacts: list[dict[str, Any]]) -> list[str]:
    ids = {
        item["artifactId"]
        for item in artifacts
        if isinstance(item, dict) and isinstance(item.get("artifactId"), str)
    }
    return sorted(ids)[:_MAX_ARTIFACT_IDS]


def _text(value: object, default: str = "") -> str:
    return value[:_MAX_TEXT] if isinstance(value, str) and value else default
