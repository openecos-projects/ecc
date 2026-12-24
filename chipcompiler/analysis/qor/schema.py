"""JSON contract for ``home/qor_report.json`` and a structural validator.

The schema mirrors the emitted subset of the spec's Draft 2020-12
contract (§13) restricted to what this engine produces. The validator is
a hand-rolled structural check (no external dependency): it enforces
required keys, enums, and numeric ranges so a malformed report fails
loudly in tests instead of silently downstream.
"""

from math import isfinite

from chipcompiler.analysis.qor.models import SCHEMA_VERSION, SUPPORTED_SCORING_ENGINES
from chipcompiler.utility.json import JsonObject

FEASIBILITY_STATUSES = ("PASS", "PHYSICAL_FAIL", "NOT_VERIFIED", "UNKNOWN")
FEASIBILITY_VERDICTS = (
    "PASS",
    "TIMING_FAIL",
    "PHYSICAL_FAIL",
    "INCOMPLETE",
    "NOT_VERIFIED",
    "UNKNOWN",
)
FAILURE_DOMAINS = (
    "none",
    "timing_only",
    "physical_only",
    "physical_and_timing",
    "artifacts_only",
)
POWER_ADVISORY_BANDS = ("LOW", "TYPICAL", "ELEVATED", "HIGH", "UNKNOWN")
POWER_REFERENCE_KINDS = ("user_budget", "user_baseline", "pdk_normalized", "none")
BOTTLENECK_CLASSES = (
    "io_constrained",
    "logic_dominated",
    "interconnect_dominated",
    "balanced",
)
EARLY_WARNING_SEVERITIES = ("NONE", "WATCH", "PRUNE")
PRIORS_MATCH_LEVELS = ("exact", "compatible", "mismatched", "builtin")
GATE_STATES = ("passed", "failed", "unavailable")
EVIDENCE_STATES = ("HIGH", "MODERATE", "LIMITED", "INSUFFICIENT", "NOT_VERIFIED")
DIMENSION_STATES = ("PASS", "FAIL", "WATCH", "OVER_PROVISIONED", "OPPORTUNITY", "UNKNOWN")
SCALAR_STATUSES = ("GREEN", "YELLOW", "ORANGE", "RED", "FAIL", "NOT_RATED")
TIERS = ("TIER_1_FEASIBILITY", "TIER_2_BOTTLENECK", "TIER_3_OPPORTUNITY")
CONFIDENCES = ("HIGH", "MEDIUM", "LOW")
DIMENSION_KEYS = ("timing", "interconnect", "area", "power", "robustness")

SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "EccQorAnalysisReport",
    "type": "object",
    "required": [
        "schema_version",
        "scoring_engine",
        "design",
        "workspace",
        "timestamp",
        "profile",
        "tclk_ns",
        "feasibility",
        "evidence",
        "qor_record",
        "power",
        "scalar_summary",
        "diagnoses",
        "inflation",
        "flow_steps",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "feasibility": {
            "required": ["status", "gates"],
            "status_enum": FEASIBILITY_STATUSES,
            "status_description": "Legacy scoring status. Use verdict and closure_gap for signoff.",
            "verdict_enum": FEASIBILITY_VERDICTS,
        },
        "evidence": {
            "required": ["index", "state", "integrity", "coverage", "consistency"],
            "state_enum": EVIDENCE_STATES,
            "unit_interval_fields": ["index", "integrity", "coverage", "consistency"],
        },
        "qor_record": {
            "dimension_keys": DIMENSION_KEYS,
            "state_enum": DIMENSION_STATES,
        },
        "scalar_summary": {
            "required": ["score", "status", "profile", "weights"],
            "optional": ["coverage", "band_provisional"],
            "status_enum": SCALAR_STATUSES,
        },
    },
}


def validate_report(report: dict) -> list:
    """Return a list of structural violations; empty means valid."""
    errors = []

    def require(condition, message):
        if not condition:
            errors.append(message)

    if not isinstance(report, dict):
        return ["report is not an object"]
    for key in SCHEMA["required"]:
        require(key in report, f"missing required key {key!r}")
    if errors:
        return errors

    def finite_number(value, *, low=None, high=None, nullable=False):
        if value is None and nullable:
            return True
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            return False
        return (low is None or value >= low) and (high is None or value <= high)

    def string_list(value):
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    require(report["schema_version"] == SCHEMA_VERSION, "schema_version must be 3")
    require(report["scoring_engine"] in SUPPORTED_SCORING_ENGINES, "unsupported scoring_engine")
    for field in ("design", "workspace", "timestamp", "profile"):
        require(isinstance(report[field], str), f"{field} must be a string")
    require(finite_number(report["tclk_ns"], low=0, nullable=True), "tclk_ns invalid")

    feasibility = report["feasibility"]
    require(isinstance(feasibility, dict), "feasibility must be an object")
    if isinstance(feasibility, dict):
        require(feasibility.get("status") in FEASIBILITY_STATUSES, "feasibility.status invalid")
        if "verdict" in feasibility and feasibility["verdict"] != "":
            require(
                feasibility["verdict"] in FEASIBILITY_VERDICTS,
                "feasibility.verdict invalid",
            )
        if "failure_domain" in feasibility:
            require(
                feasibility["failure_domain"] in FAILURE_DOMAINS,
                "feasibility.failure_domain invalid",
            )
        if "closure_gap" in feasibility:
            require(
                feasibility["closure_gap"] is None or isinstance(feasibility["closure_gap"], str),
                "feasibility.closure_gap invalid",
            )
        gates = feasibility.get("gates")
        require(isinstance(gates, list), "feasibility.gates must be a list")
        if isinstance(gates, list):
            for gate in gates:
                valid_gate = isinstance(gate, dict)
                require(
                    valid_gate and isinstance(gate.get("id"), str) and gate["id"],
                    "gate requires an id",
                )
                if not valid_gate:
                    continue
                require(gate.get("state") in GATE_STATES, "gate state invalid")
                require(isinstance(gate.get("stage"), str), "gate.stage must be a string")
                require(isinstance(gate.get("predicate"), str), "gate.predicate must be a string")
                require(
                    isinstance(gate.get("blocks_tapeout"), bool), "gate.blocks_tapeout must be bool"
                )
                require(string_list(gate.get("metrics")), "gate.metrics must be a string list")
                require(
                    gate.get("availability") is None or isinstance(gate.get("availability"), str),
                    "gate.availability invalid",
                )
                require(
                    gate.get("reason") is None or isinstance(gate.get("reason"), str),
                    "gate.reason invalid",
                )
                timing = gate.get("timing_slack")
                if timing is not None:
                    valid_timing = isinstance(timing, dict)
                    require(valid_timing, "gate.timing_slack must be an object or null")
                    if valid_timing:
                        for field in ("ws_ns", "wns_ns", "tns_ns"):
                            require(
                                finite_number(timing.get(field), nullable=True),
                                f"timing_slack.{field} invalid",
                            )
                        require(
                            finite_number(timing.get("nvp"), low=0, nullable=True),
                            "timing_slack.nvp invalid",
                        )
                        require(
                            timing.get("worst_corner") is None
                            or isinstance(timing.get("worst_corner"), str),
                            "timing_slack.worst_corner invalid",
                        )

    evidence = report["evidence"]
    require(isinstance(evidence, dict), "evidence must be an object")
    if isinstance(evidence, dict):
        require(evidence.get("state") in EVIDENCE_STATES, "evidence.state invalid")
        require(
            finite_number(evidence.get("index"), low=0, high=100, nullable=True),
            "evidence.index out of range",
        )
        for field in ("integrity", "coverage", "consistency"):
            require(
                finite_number(evidence.get(field), low=0, high=1, nullable=True),
                f"evidence.{field} out of range",
            )

    def validate_feature(feature: object, label: str = "feature") -> None:
        if not isinstance(feature, dict):
            errors.append(f"{label} must be an object")
            return
        fields = JsonObject(feature)
        for field in (
            "feature_id",
            "unit",
            "formula",
            "classification",
            "semantic_class",
        ):
            require(isinstance(fields.get(field), str), f"{label}.{field} must be a string")
        require(finite_number(fields.get("value"), nullable=True), f"{label}.value invalid")
        require(
            fields.get("state")
            in ("PASS", "FAIL", "WATCH", "OPPORTUNITY", "UNKNOWN", "NOT_APPLICABLE"),
            f"{label}.state invalid",
        )
        require(
            string_list(fields.get("input_metric_ids")),
            f"{label}.input_metric_ids invalid",
        )
        require(
            isinstance(fields.get("input_source_artifacts"), list),
            f"{label}.input_source_artifacts invalid",
        )

    qor_record = report["qor_record"]
    require(isinstance(qor_record, dict), "qor_record must be an object")
    if isinstance(qor_record, dict):
        for key in DIMENSION_KEYS:
            dimension = qor_record.get(key)
            if not isinstance(dimension, dict):
                errors.append(f"qor_record.{key} missing")
                continue
            require(dimension.get("key") == key, f"qor_record.{key}.key mismatch")
            require(
                finite_number(dimension.get("value"), low=0, high=100, nullable=True),
                f"qor_record.{key}.value invalid",
            )
            require(dimension.get("state") in DIMENSION_STATES, f"qor_record.{key}.state invalid")
            features = dimension.get("features")
            require(isinstance(features, list), f"qor_record.{key}.features must be a list")
            if isinstance(features, list):
                for feature in features:
                    validate_feature(feature)

    supplementary = report.get("supplementary_features", [])
    require(isinstance(supplementary, list), "supplementary_features must be a list")
    for feature in supplementary if isinstance(supplementary, list) else []:
        validate_feature(feature, "supplementary feature")

    power = report["power"]
    require(isinstance(power, dict), "power must be an object")
    if isinstance(power, dict):
        for field in ("total_uw", "budget_uw"):
            require(
                finite_number(power.get(field), low=0, nullable=True),
                f"power.{field} invalid",
            )
        require(
            power.get("source_path") is None or isinstance(power.get("source_path"), str),
            "power.source_path invalid",
        )
        require(
            power.get("source_kind") in (None, "signoff", "synthesis"),
            "power.source_kind invalid",
        )
        require(
            power.get("corner") is None or isinstance(power.get("corner"), str),
            "power.corner invalid",
        )
        if "normalized_uw_per_mhz_kgate" in power:
            require(
                finite_number(power["normalized_uw_per_mhz_kgate"], low=0, nullable=True),
                "power.normalized_uw_per_mhz_kgate invalid",
            )
        if "advisory_band" in power:
            require(
                power["advisory_band"] in POWER_ADVISORY_BANDS,
                "power.advisory_band invalid",
            )
        if "reference_kind" in power:
            require(
                power["reference_kind"] in POWER_REFERENCE_KINDS,
                "power.reference_kind invalid",
            )

    if "calibration_preset" in report:
        preset = report["calibration_preset"]
        require(isinstance(preset, str) and bool(preset.strip()), "invalid calibration_preset")

    for field in ("scalar_summary", "interim_summary", "quality_potential_summary"):
        summary = report.get(field)
        if field in ("interim_summary", "quality_potential_summary") and summary is None:
            continue
        require(isinstance(summary, dict), f"{field} must be an object")
        if isinstance(summary, dict):
            require(
                {"score", "status", "profile", "weights"} <= summary.keys(),
                f"{field} missing required keys",
            )
            require(summary.get("status") in SCALAR_STATUSES, f"{field}.status invalid")
            require(
                finite_number(summary.get("score"), low=0, high=100, nullable=True),
                f"{field}.score out of range",
            )
            require(isinstance(summary.get("profile"), str), f"{field}.profile must be a string")
            require(isinstance(summary.get("weights"), dict), f"{field}.weights must be an object")
            # Optional (added without a schema bump): older reports omit them.
            if "coverage" in summary:
                require(
                    finite_number(summary["coverage"], low=0, high=1, nullable=True),
                    f"{field}.coverage out of range",
                )
            if "band_provisional" in summary:
                require(
                    isinstance(summary["band_provisional"], bool),
                    f"{field}.band_provisional must be a boolean",
                )

    diagnoses = report["diagnoses"]
    require(isinstance(diagnoses, list), "diagnoses must be a list")
    if isinstance(diagnoses, list):
        for diagnosis in diagnoses:
            valid_diagnosis = isinstance(diagnosis, dict)
            require(
                valid_diagnosis
                and isinstance(diagnosis.get("diagnosis_id"), str)
                and diagnosis["diagnosis_id"],
                "diagnosis requires id",
            )
            if not valid_diagnosis:
                continue
            require(isinstance(diagnosis.get("state"), str), "diagnosis.state invalid")
            require(
                finite_number(diagnosis.get("severity"), low=0, high=1),
                "diagnosis severity invalid",
            )
            require(
                diagnosis.get("diagnosis_confidence") in CONFIDENCES, "diagnosis_confidence invalid"
            )
            require(
                string_list(diagnosis.get("trigger_features")), "diagnosis.trigger_features invalid"
            )
            require(
                string_list(diagnosis.get("affected_dimensions")),
                "diagnosis.affected_dimensions invalid",
            )
            require(
                isinstance(diagnosis.get("interpretation"), str), "diagnosis.interpretation invalid"
            )
            if "priority_tier" in diagnosis:
                tier = diagnosis["priority_tier"]
                require(
                    isinstance(tier, int) and not isinstance(tier, bool) and 0 <= tier <= 6,
                    "diagnosis.priority_tier invalid",
                )
            if "root_cause_code" in diagnosis:
                require(
                    diagnosis["root_cause_code"] is None
                    or isinstance(diagnosis["root_cause_code"], str),
                    "diagnosis.root_cause_code invalid",
                )
            interventions = diagnosis.get("interventions")
            require(isinstance(interventions, list), "diagnosis.interventions must be a list")
            if isinstance(interventions, list):
                for intervention in interventions:
                    valid_intervention = isinstance(intervention, dict)
                    require(valid_intervention, "intervention must be an object")
                    if valid_intervention:
                        require(
                            isinstance(intervention.get("hypothesis"), str),
                            "intervention.hypothesis invalid",
                        )
                        require(intervention.get("tier") in TIERS, "intervention tier invalid")
                        require(
                            intervention.get("confidence") in CONFIDENCES,
                            "intervention confidence invalid",
                        )
                        if "rerun_from_step" in intervention:
                            require(
                                intervention["rerun_from_step"] is None
                                or isinstance(intervention["rerun_from_step"], str),
                                "intervention.rerun_from_step invalid",
                            )
                        if "param_patch" in intervention:
                            require(
                                intervention["param_patch"] is None
                                or isinstance(intervention["param_patch"], dict),
                                "intervention.param_patch invalid",
                            )

    inflation = report["inflation"]
    require(isinstance(inflation, dict), "inflation must be an object")
    if isinstance(inflation, dict):
        for field in ("i_place", "i_route", "i_total", "congestion_severity"):
            require(
                finite_number(inflation.get(field), low=0, nullable=True),
                f"inflation.{field} invalid",
            )
        require(
            inflation.get("compatibility_status")
            in ("EXACT_COMPATIBLE", "MAPPED_COMPATIBLE", "INCOMPATIBLE"),
            "inflation.compatibility_status invalid",
        )
    require(isinstance(report["flow_steps"], dict), "flow_steps must be an object")
    require(string_list(report.get("config_warnings", [])), "config_warnings must be a string list")

    anatomy = report.get("critical_path_anatomy")
    if anatomy is not None:
        require(isinstance(anatomy, dict), "critical_path_anatomy must be an object or null")
        if isinstance(anatomy, dict):
            require(
                isinstance(anatomy.get("analysis_type"), str) and bool(anatomy["analysis_type"]),
                "critical_path_anatomy.analysis_type must be a string",
            )
            require(
                anatomy.get("worst_corner") is None or isinstance(anatomy.get("worst_corner"), str),
                "critical_path_anatomy.worst_corner invalid",
            )
            for field in ("path_id", "path_group", "start_point", "end_point"):
                require(
                    isinstance(anatomy.get(field), str),
                    f"critical_path_anatomy.{field} must be a string",
                )
            require(
                finite_number(anatomy.get("slack_ns")),
                "critical_path_anatomy.slack_ns invalid",
            )
            for field in ("arrival_ns", "required_ns"):
                require(
                    finite_number(anatomy.get(field), nullable=True),
                    f"critical_path_anatomy.{field} invalid",
                )
            for field in ("logic_levels", "buffer_count"):
                val = anatomy.get(field)
                require(
                    isinstance(val, int) and not isinstance(val, bool) and val >= 0,
                    f"critical_path_anatomy.{field} invalid",
                )
            for field in ("cell_delay_ns", "net_delay_ns", "total_data_delay_ns"):
                require(
                    finite_number(anatomy.get(field)),
                    f"critical_path_anatomy.{field} invalid",
                )
            for field in ("cell_delay_pct", "net_delay_pct"):
                require(
                    finite_number(anatomy.get(field), low=0, high=100),
                    f"critical_path_anatomy.{field} out of range",
                )
            require(
                isinstance(anatomy.get("is_io_path"), bool),
                "critical_path_anatomy.is_io_path must be a boolean",
            )
            require(
                anatomy.get("bottleneck_class") in BOTTLENECK_CLASSES,
                "critical_path_anatomy.bottleneck_class invalid",
            )

    trajectory = report.get("stage_trajectory")
    if trajectory is not None:
        require(isinstance(trajectory, dict), "stage_trajectory must be an object or null")
        if isinstance(trajectory, dict):
            points = trajectory.get("points")
            require(isinstance(points, list), "stage_trajectory.points must be a list")
            if isinstance(points, list):
                for point in points:
                    valid_pt = isinstance(point, dict)
                    require(valid_pt, "stage_trajectory point must be an object")
                    if not valid_pt:
                        continue
                    require(
                        isinstance(point.get("step"), str) and bool(point["step"]),
                        "stage_trajectory point requires step",
                    )
                    cc = point.get("cell_count")
                    require(
                        cc is None
                        or (isinstance(cc, int) and not isinstance(cc, bool) and cc >= 0),
                        "stage_trajectory.cell_count invalid",
                    )
                    for field in ("cell_growth_vs_synth", "std_ut", "congestion_severity"):
                        require(
                            finite_number(point.get(field), low=0, nullable=True),
                            f"stage_trajectory.{field} invalid",
                        )
                    for field in ("setup_wns_ns", "hold_wns_ns"):
                        require(
                            finite_number(point.get(field), nullable=True),
                            f"stage_trajectory.{field} invalid",
                        )
            require(
                finite_number(trajectory.get("final_cell_growth"), low=0, nullable=True),
                "stage_trajectory.final_cell_growth invalid",
            )
            require(
                trajectory.get("sharpest_growth_step") is None
                or isinstance(trajectory.get("sharpest_growth_step"), str),
                "stage_trajectory.sharpest_growth_step invalid",
            )
            require(
                finite_number(trajectory.get("sharpest_growth_delta"), nullable=True),
                "stage_trajectory.sharpest_growth_delta invalid",
            )

    warning = report.get("pre_route_early_warning")
    if warning is not None:
        require(isinstance(warning, dict), "pre_route_early_warning must be an object or null")
        if isinstance(warning, dict):
            require(
                isinstance(warning.get("triggered"), bool),
                "pre_route_early_warning.triggered must be a boolean",
            )
            if "automatic_stop" in warning:
                require(
                    warning["automatic_stop"] is False,
                    "pre_route_early_warning.automatic_stop must be false",
                )
            require(
                warning.get("severity") in EARLY_WARNING_SEVERITIES,
                "pre_route_early_warning.severity invalid",
            )
            require(
                string_list(warning.get("reasons")),
                "pre_route_early_warning.reasons invalid",
            )
            for field in ("std_ut_guard", "congestion_limit", "setup_wns_period_ratio_guard"):
                require(
                    finite_number(warning.get(field)),
                    f"pre_route_early_warning.{field} invalid",
                )
            for field in ("recommended_action", "rerun_from_step"):
                require(
                    warning.get(field) is None or isinstance(warning.get(field), str),
                    f"pre_route_early_warning.{field} invalid",
                )

    if "prescriptions" in report:
        prescriptions = report["prescriptions"]
        require(isinstance(prescriptions, list), "prescriptions must be a list")
        if isinstance(prescriptions, list):
            for rx in prescriptions:
                valid_rx = isinstance(rx, dict)
                require(valid_rx, "prescription must be an object")
                if not valid_rx:
                    continue
                rank = rx.get("priority_rank")
                tier = rx.get("priority_tier")
                require(
                    isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1,
                    "prescription.priority_rank invalid",
                )
                require(
                    isinstance(tier, int) and not isinstance(tier, bool) and 0 <= tier <= 6,
                    "prescription.priority_tier invalid",
                )
                for field in (
                    "root_cause_code",
                    "title",
                    "summary",
                    "recommended_recipe",
                    "cli_command",
                    "expected_impact",
                ):
                    require(
                        isinstance(rx.get(field), str),
                        f"prescription.{field} must be a string",
                    )
                require(
                    rx.get("rerun_from_step") is None or isinstance(rx.get("rerun_from_step"), str),
                    "prescription.rerun_from_step invalid",
                )
                require(
                    isinstance(rx.get("param_patch"), dict),
                    "prescription.param_patch must be an object",
                )
                require(
                    string_list(rx.get("guardrails")),
                    "prescription.guardrails invalid",
                )
                require(
                    rx.get("escalation") is None or isinstance(rx.get("escalation"), str),
                    "prescription.escalation invalid",
                )
                require(
                    rx.get("confidence") in CONFIDENCES,
                    "prescription.confidence invalid",
                )

    priors_src = report.get("priors_source")
    if priors_src is not None:
        require(isinstance(priors_src, dict), "priors_source must be an object or null")
        if isinstance(priors_src, dict):
            require(
                priors_src.get("path") is None or isinstance(priors_src.get("path"), str),
                "priors_source.path invalid",
            )
            require(
                priors_src.get("release_id") is None
                or isinstance(priors_src.get("release_id"), str),
                "priors_source.release_id invalid",
            )
            require(
                priors_src.get("match_level") in PRIORS_MATCH_LEVELS,
                "priors_source.match_level invalid",
            )
            require(
                isinstance(priors_src.get("active"), bool),
                "priors_source.active must be a boolean",
            )

    return errors
