"""Typed records for schema-v3 ECC QoR reports.

Physical design quality (``Qphys``), physical signoff feasibility, and
measurement evidence completeness are three distinct semantic domains;
their records are never merged. Every score coordinate is ``[0, 100] or
None`` — a dimension that cannot be evaluated is ``None`` with an
explicit ``UNKNOWN`` state, never zero.
"""

import dataclasses

SCHEMA_VERSION = 3
SCORING_ENGINE = "qor-v4"
SUPPORTED_SCORING_ENGINES = ("qor-v3", "qor-v4")


def to_dict(value):
    """Convert nested dataclasses/lists/dicts into JSON-safe structures."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_dict(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, (list, tuple)):
        return [to_dict(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_dict(item) for key, item in value.items()}
    return value


@dataclasses.dataclass(frozen=True)
class SourceArtifact:
    metric: str
    path: str
    selector: str


@dataclasses.dataclass(frozen=True)
class FeatureRecord:
    feature_id: str
    value: float | None
    unit: str
    formula: str
    classification: str
    semantic_class: str
    state: str
    input_metric_ids: list
    input_source_artifacts: list
    interpretation: str = ""
    compatibility: dict | None = None


@dataclasses.dataclass(frozen=True)
class QorDimension:
    key: str
    value: float | None
    state: str
    features: list


@dataclasses.dataclass(frozen=True)
class SlackView:
    ws_ns: float | None
    wns_ns: float | None
    tns_ns: float | None = None
    nvp: int | None = None
    worst_corner: str | None = None


@dataclasses.dataclass(frozen=True)
class FeasibilityGate:
    id: str
    stage: str
    state: str  # passed | failed | unavailable
    predicate: str
    blocks_tapeout: bool
    metrics: list
    # Why an unavailable gate could not be evaluated: the stage never
    # completed ("not_verified") or it completed with missing/corrupt
    # evidence ("corrupt"). None when state is not "unavailable".
    availability: str | None = None
    timing_slack: SlackView | None = None
    # Cause of a "corrupt" availability when evidence is incomplete or
    # inconsistent (e.g. per-corner STA summaries vs the aggregate metric).
    reason: str | None = None


@dataclasses.dataclass(frozen=True)
class Feasibility:
    status: str  # Legacy scoring status. Use verdict for signoff and reporting.
    gates: list
    verdict: str = ""  # PASS | TIMING_FAIL | PHYSICAL_FAIL | INCOMPLETE
    failure_domain: str = (
        "none"  # none | timing_only | physical_only | physical_and_timing | artifacts_only
    )
    closure_gap: str | None = None


@dataclasses.dataclass(frozen=True)
class Evidence:
    index: float | None
    state: str  # HIGH | MODERATE | LIMITED | INSUFFICIENT | NOT_VERIFIED
    integrity: float | None
    coverage: float | None
    consistency: float | None


@dataclasses.dataclass(frozen=True)
class Intervention:
    hypothesis: str
    tier: str  # TIER_1_FEASIBILITY | TIER_2_BOTTLENECK | TIER_3_OPPORTUNITY
    confidence: str  # HIGH | MEDIUM | LOW
    parameter_knob: str | None = None
    validation_procedure: str | None = None
    rerun_from_step: str | None = None
    param_patch: dict | None = None


@dataclasses.dataclass(frozen=True)
class SupportingMetric:
    name: str
    value: object  # number or string
    unit: str
    source: str


@dataclasses.dataclass(frozen=True)
class Diagnosis:
    diagnosis_id: str
    state: str
    severity: float
    diagnosis_confidence: str
    trigger_features: list
    supporting_metrics: list
    interpretation: str
    affected_dimensions: list
    interventions: list
    intervention_confidence: str
    validation_required: str | None = None
    priority_tier: int = 5
    root_cause_code: str | None = None


@dataclasses.dataclass(frozen=True)
class ScalarSummary:
    score: float | None
    status: str  # GREEN | YELLOW | ORANGE | RED | FAIL | NOT_RATED
    profile: str
    weights: dict
    # Sum of the profile weights of the evaluated dimensions (0..1). The
    # score re-normalizes over them, so coverage < 1 means the band is
    # provisional: missing evidence can raise the number. None when no
    # score is produced (FAIL / NOT_RATED).
    coverage: float | None = None
    band_provisional: bool = False


@dataclasses.dataclass(frozen=True)
class InflationView:
    """Tri-partite interconnect decomposition under D-C degradation.

    ``i_route``/``i_total`` require place→route net compatibility; while
    the toolchain emits no net mapping they stay UNKNOWN and QI falls
    back to routed signal inflation or same-netlist placement inflation.
    """

    i_place: float | None
    i_route: float | None
    i_total: float | None
    congestion_severity: float | None
    compatibility_status: str


@dataclasses.dataclass(frozen=True)
class PowerObservation:
    """Raw power observation used by the QoR report and GUI breakdown."""

    total_uw: float | None
    budget_uw: float | None
    source_path: str | None
    source_kind: str | None  # signoff | synthesis
    corner: str | None
    normalized_uw_per_mhz_kgate: float | None = None
    advisory_band: str = "UNKNOWN"  # LOW | TYPICAL | ELEVATED | HIGH | UNKNOWN
    reference_kind: str = "none"  # user_budget | user_baseline | pdk_normalized | none


@dataclasses.dataclass(frozen=True)
class CriticalPathAnatomy:
    """Worst setup or failing hold path. Delay shares are percentages (0–100)."""

    analysis_type: str  # setup | hold
    worst_corner: str | None
    path_id: str
    path_group: str
    start_point: str
    end_point: str
    slack_ns: float
    arrival_ns: float | None
    required_ns: float | None
    logic_levels: int
    buffer_count: int
    cell_delay_ns: float
    net_delay_ns: float
    total_data_delay_ns: float
    cell_delay_pct: float
    net_delay_pct: float
    is_io_path: bool
    bottleneck_class: str  # io_constrained | logic_dominated | interconnect_dominated | balanced


@dataclasses.dataclass(frozen=True)
class StageTrajectoryPoint:
    """One flow stage snapshot for cross-stage growth and density tracking."""

    step: str
    cell_count: int | None = None
    cell_growth_vs_synth: float | None = None
    std_ut: float | None = None
    setup_wns_ns: float | None = None
    hold_wns_ns: float | None = None
    congestion_severity: float | None = None


@dataclasses.dataclass(frozen=True)
class StageTrajectory:
    """Cross-stage cell growth, utilization, and timing trajectory."""

    points: list
    final_cell_growth: float | None = None
    sharpest_growth_step: str | None = None
    sharpest_growth_delta: float | None = None


@dataclasses.dataclass(frozen=True)
class PreRouteEarlyWarning:
    """Pre-route risk only. Historical reports may carry PRUNE severity."""

    triggered: bool
    severity: str  # NONE | WATCH | PRUNE
    reasons: list
    std_ut_guard: float
    congestion_limit: float
    setup_wns_period_ratio_guard: float
    recommended_action: str | None = None
    rerun_from_step: str | None = None
    automatic_stop: bool = False


@dataclasses.dataclass(frozen=True)
class ActionablePrescription:
    """Prioritized, parameter-validated engineering prescription."""

    priority_rank: int
    priority_tier: int  # 0..6
    root_cause_code: str
    title: str
    summary: str
    rerun_from_step: str | None
    recommended_recipe: str
    param_patch: dict
    cli_command: str
    expected_impact: str
    guardrails: list
    escalation: str | None = None
    confidence: str = "MEDIUM"


@dataclasses.dataclass(frozen=True)
class QorAnalysis:
    schema_version: int
    scoring_engine: str
    design: str
    workspace: str
    timestamp: str
    profile: str
    tclk_ns: float | None
    feasibility: Feasibility
    evidence: Evidence
    qor_record: dict  # dimension key -> QorDimension
    scalar_summary: ScalarSummary
    diagnoses: list
    inflation: InflationView
    power: PowerObservation
    flow_steps: dict  # step value -> persisted state snapshot
    config_warnings: list
    # Published-only observability features (never scored); additive to report contract.
    supplementary_features: list = dataclasses.field(default_factory=list)

    calibration_preset: str = "default"
    interim_summary: ScalarSummary | None = None
    quality_potential_summary: ScalarSummary | None = None
    critical_path_anatomy: CriticalPathAnatomy | None = None
    stage_trajectory: StageTrajectory | None = None
    pre_route_early_warning: PreRouteEarlyWarning | None = None
    prescriptions: list = dataclasses.field(default_factory=list)
    priors_source: dict | None = None

    def to_dict(self) -> dict:
        result = to_dict(self)
        if not isinstance(result, dict):
            raise TypeError("QorAnalysis did not serialize to an object")
        return result

    @property
    def overall_score(self) -> float | None:
        return self.scalar_summary.score

    @property
    def dimension_scores(self) -> list:
        return sorted(self.qor_record.values(), key=lambda dim: dim.key)
