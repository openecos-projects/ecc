"""Supplementary observations published alongside the five QoR dimensions."""

from chipcompiler.analysis.qor import feature_registry
from chipcompiler.analysis.qor.loader import QorInputs
from chipcompiler.analysis.qor.models import FeatureRecord, SourceArtifact


def _add_supplementary_feature(
    out: dict,
    inputs,
    feature_id: str,
    value,
    state: str,
    interpretation: str,
    artifacts: list | None = None,
    *,
    none_state: str = "UNKNOWN",
) -> None:
    entry = feature_registry.SUPPLEMENTARY_FEATURE_REGISTRY[feature_id]
    metric_ids = list(entry["input_metric_ids"])
    resolved_state = state if value is not None else none_state
    out[feature_id] = feature_registry.make_record(
        feature_id,
        value,
        resolved_state,
        feature_registry.metric_artifacts(inputs, metric_ids) if artifacts is None else artifacts,
        interpretation=interpretation,
        input_metric_ids=metric_ids,
    )


def _slack_feature_state(value) -> str:
    return "PASS" if value is not None and value >= 0 else "FAIL"


def supplementary_features(inputs: QorInputs) -> dict[str, FeatureRecord]:
    """Features published in the report for observability without changing scores or gates."""
    out: dict = {}
    total, overflowed = inputs.egr_gcell_count, inputs.egr_overflowed_gcell_count
    fraction = overflowed / total if overflowed is not None and total and total > 0 else None
    artifacts = []
    if fraction is not None and inputs.egr_grid_source_path:
        artifacts = [
            SourceArtifact(
                metric="place_congestion_egr_overflow_total",
                path=inputs.egr_grid_source_path,
                selector=(
                    "/details[id=place_map_metrics]/summary"
                    "/maps[group=congestion,metric=egr,direction=union]"
                ),
            )
        ]
    _add_supplementary_feature(
        out,
        inputs,
        "F_PL_EGR_OVERFLOW_GCELL_FRAC",
        fraction,
        "PASS",
        "Share of global-route GCells with overflow; size-normalized congestion indicator.",
        artifacts=artifacts,
    )

    tclk = inputs.tclk_ns
    setup_tns = inputs.value("sta_setup_tns")
    hold_tns = inputs.value("sta_hold_tns")
    _add_supplementary_feature(
        out,
        inputs,
        "F_STA_SETUP_TNS",
        setup_tns,
        _slack_feature_state(setup_tns),
        "Signed setup total negative slack (ns).",
    )
    _add_supplementary_feature(
        out,
        inputs,
        "F_STA_HOLD_TNS",
        hold_tns,
        _slack_feature_state(hold_tns),
        "Signed hold total negative slack (ns).",
    )
    tns_norm = setup_tns / tclk if setup_tns is not None and tclk and tclk > 0 else None
    _add_supplementary_feature(
        out,
        inputs,
        "F_STA_SETUP_TNS_NORM",
        tns_norm,
        _slack_feature_state(tns_norm),
        "Setup TNS in clock periods; comparable across designs and clock targets.",
    )
    for feature_id, metric_id, label in (
        ("F_STA_SETUP_FEP", "sta_setup_violation_count", "setup"),
        ("F_STA_HOLD_FEP", "sta_hold_violation_count", "hold"),
    ):
        count = inputs.value(metric_id)
        _add_supplementary_feature(
            out,
            inputs,
            feature_id,
            count,
            "PASS" if count == 0 else "FAIL",
            f"Failing {label} endpoint count; the endpoint population is not "
            "emitted, so no fraction is derived.",
        )
    hold_ws = inputs.value("sta_hold_wns")
    hold_headroom = hold_ws / tclk if tclk and tclk > 0 and hold_ws is not None else None
    _add_supplementary_feature(
        out,
        inputs,
        "F_STA_HOLD_HEADROOM",
        hold_headroom,
        _slack_feature_state(hold_headroom),
        "Signed worst hold slack in clock periods.",
    )
    setup_ws = inputs.value("sta_setup_wns")
    # Effective clock period stays finite for negative slack where Fmax can diverge.
    raw_teff = (tclk - setup_ws) if tclk and tclk > 0 and setup_ws is not None else None
    teff = raw_teff if raw_teff is not None and raw_teff > 0 else None
    _add_supplementary_feature(
        out,
        inputs,
        "F_STA_TEFF_NS",
        teff,
        _slack_feature_state(setup_ws),
        "Effective clock period (Tclk - setup WS) in nanoseconds.",
    )
    setup_fep = inputs.value("sta_setup_violation_count")
    # Average violation depth separates slack-wall failures from isolated outlier paths.
    avd = (
        abs(setup_tns) / setup_fep
        if setup_tns is not None and setup_fep is not None and setup_fep > 0
        else None
    )
    _add_supplementary_feature(
        out,
        inputs,
        "F_STA_AVD_NS",
        avd,
        "FAIL",
        "Average setup violation depth (|TNS| / NVP) in nanoseconds.",
        none_state="NOT_APPLICABLE" if setup_fep == 0 else "UNKNOWN",
    )
    cts_buf_area = inputs.value("cts_buffer_area")
    syn_cell_area = inputs.value("synthesis_cell_area")
    cts_area_overhead = (
        cts_buf_area / syn_cell_area
        if cts_buf_area is not None and syn_cell_area is not None and syn_cell_area > 0
        else None
    )
    _add_supplementary_feature(
        out,
        inputs,
        "F_CTS_AREA_OVERHEAD",
        cts_area_overhead,
        "PASS" if cts_area_overhead is not None and cts_area_overhead <= 0.15 else "WATCH",
        "Clock buffer silicon area relative to synthesized logic cell area.",
    )
    return out
