"""ECC QoR workspace analysis and reporting.

Single source of truth for QoR scoring: build a workspace-level
analysis from the per-step analysis artifacts, emit the versioned
``home/qor_report.json`` contract, and render the CLI text report.
The GUI is a renderer of this report, not a second scorer.
"""

from datetime import UTC, datetime
from pathlib import Path

from chipcompiler.analysis.qor import schema as qor_schema
from chipcompiler.analysis.qor.delta import compare_qor_analyses, render_qor_delta
from chipcompiler.analysis.qor.diagnosis import build_diagnoses
from chipcompiler.analysis.qor.dimensions import evaluate_dimensions
from chipcompiler.analysis.qor.evidence import evaluate_evidence
from chipcompiler.analysis.qor.feasibility import evaluate_feasibility
from chipcompiler.analysis.qor.features import compute_features
from chipcompiler.analysis.qor.loader import load_workspace_qor_inputs
from chipcompiler.analysis.qor.models import (
    SCHEMA_VERSION,
    SCORING_ENGINE,
    InflationView,
    PowerObservation,
    QorAnalysis,
)
from chipcompiler.analysis.qor.prescriptions import build_prescriptions
from chipcompiler.analysis.qor.scoring import (
    evaluate_interim_summary,
    evaluate_quality_potential_summary,
    evaluate_scalar_summary,
)
from chipcompiler.analysis.qor.trajectory import evaluate_pre_route_early_warning
from chipcompiler.utility.json import json_write

REPORT_FILENAME = "qor_report.json"


def _build_power_observation(inputs) -> PowerObservation:
    total_uw = inputs.power_total_uw
    tclk_ns = inputs.tclk_ns
    synth_cells = inputs.value("synthesis_cell_count")
    normalized: float | None = None
    advisory_band = "UNKNOWN"
    if (
        total_uw is not None
        and tclk_ns is not None
        and tclk_ns > 0
        and synth_cells is not None
        and synth_cells > 0
    ):
        freq_mhz = 1000.0 / tclk_ns
        norm_val = total_uw / (freq_mhz * (synth_cells / 1000.0))
        normalized = norm_val
        if norm_val <= 1.2:
            advisory_band = "LOW"
        elif norm_val <= 2.5:
            advisory_band = "TYPICAL"
        elif norm_val <= 4.5:
            advisory_band = "ELEVATED"
        else:
            advisory_band = "HIGH"

    budget_source = getattr(inputs, "power_budget_source", "none")
    if budget_source in ("user_budget", "user_baseline"):
        reference_kind = budget_source
    elif inputs.power_budget_uw is not None:
        reference_kind = "user_budget"
    elif normalized is not None:
        reference_kind = "pdk_normalized"
    else:
        reference_kind = "none"

    return PowerObservation(
        total_uw=total_uw,
        budget_uw=inputs.power_budget_uw,
        source_path=inputs.power_source_path,
        source_kind=inputs.power_source_kind,
        corner=inputs.power_corner,
        normalized_uw_per_mhz_kgate=normalized,
        advisory_band=advisory_band,
        reference_kind=reference_kind,
    )


def build_qor_analysis(workspace) -> QorAnalysis:
    """Analyze one workspace's current analysis outputs (spec §14.2 facade)."""
    inputs = load_workspace_qor_inputs(workspace)
    bundle = compute_features(inputs)
    dimensions = evaluate_dimensions(bundle, inputs)
    feasibility = evaluate_feasibility(inputs)
    evidence = evaluate_evidence(inputs, bundle)
    scalar = evaluate_scalar_summary(feasibility, dimensions, inputs.profile)
    interim = evaluate_interim_summary(feasibility, dimensions, inputs.profile)
    potential = evaluate_quality_potential_summary(feasibility, dimensions, inputs.profile)
    early_warning = evaluate_pre_route_early_warning(inputs, bundle, inputs.priors)
    prescriptions = build_prescriptions(
        feasibility,
        dimensions,
        bundle,
        inputs,
        anatomy=inputs.critical_path_anatomy,
    )
    diagnoses = build_diagnoses(
        feasibility, dimensions, bundle, inputs, prescriptions=prescriptions
    )
    priors_meta = inputs.priors.metadata() if getattr(inputs, "priors", None) is not None else None

    return QorAnalysis(
        schema_version=SCHEMA_VERSION,
        scoring_engine=SCORING_ENGINE,
        design=inputs.design,
        workspace=inputs.workspace_path,
        timestamp=datetime.now(UTC).isoformat(),
        profile=inputs.profile,
        tclk_ns=inputs.tclk_ns,
        feasibility=feasibility,
        evidence=evidence,
        qor_record=dimensions,
        scalar_summary=scalar,
        interim_summary=interim,
        quality_potential_summary=potential,
        calibration_preset=inputs.calibration_preset,
        diagnoses=diagnoses,
        inflation=InflationView(
            i_place=bundle.i_place,
            i_route=bundle.i_route,
            i_total=bundle.i_total,
            congestion_severity=bundle.congestion_severity,
            compatibility_status=(
                bundle.compatibility.status if bundle.compatibility else "INCOMPATIBLE"
            ),
        ),
        power=_build_power_observation(inputs),
        flow_steps=dict(inputs.flow_states),
        config_warnings=list(inputs.config_warnings),
        supplementary_features=list(bundle.supplementary.values()),
        critical_path_anatomy=inputs.critical_path_anatomy,
        stage_trajectory=inputs.stage_trajectory,
        pre_route_early_warning=early_warning,
        prescriptions=prescriptions,
        priors_source=priors_meta,
    )


def report_path(workspace) -> Path:
    return Path(workspace.directory) / "home" / REPORT_FILENAME


def write_qor_report(workspace, analysis=None) -> Path:
    """Persist the versioned report consumed by ECOS Studio (hard cut)."""
    analysis = analysis if analysis is not None else build_qor_analysis(workspace)
    payload = analysis.to_dict()
    violations = qor_schema.validate_report(payload)
    if violations:
        raise ValueError(f"qor report failed schema validation: {violations}")
    destination = report_path(workspace)
    if not json_write(file_path=destination, data=payload):
        raise OSError(f"failed to write qor report: {destination}")
    return destination


def refresh_workspace_qor_report(workspace) -> Path:
    """Post-step hook entry point; callers own exception handling."""
    return write_qor_report(workspace)


def render_qor_analysis(analysis, inputs=None) -> str:
    from chipcompiler.analysis.qor.renderer import render

    return render(analysis, inputs)


__all__ = [
    "build_qor_analysis",
    "compare_qor_analyses",
    "render_qor_analysis",
    "render_qor_delta",
    "refresh_workspace_qor_report",
    "report_path",
    "write_qor_report",
]
