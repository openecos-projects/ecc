from pathlib import Path

from chipcompiler.analysis.qor.calibration import (
    OVER_PROVISION_FRACTION,
    suggested_frequency_mhz,
)
from chipcompiler.analysis.qor.sta import (
    read_sta_qor_summary,
    read_sta_timing_paths,
    sta_qor_summary_paths,
    sta_timing_paths_paths,
    target_period_ns,
)
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.ecc.measurements.artifacts import save_step_feature_facts
from chipcompiler.tools.ecc.measurements.corners import _sta_signoff_metrics
from chipcompiler.tools.ecc.measurements.physical import _add_number_metric, build_metrics_db
from chipcompiler.tools.ecc.measurements.timing import (
    _save_sta_timing_issues,
    _sta_path_group_metrics,
)
from chipcompiler.tools.ecc.measurements.warnings import sta_warnings
from chipcompiler.tools.ecc.qor_gates import (
    STA_DRV_METRIC_IDS,
)
from chipcompiler.utility import json_read


def sta_measurements(workspace: Workspace, step: EccStep) -> dict | None:
    """
    Build STA multi-corner timing summary metrics.
    """
    metrics = {}
    metrics.update(build_metrics_db(workspace, step))

    feature_dir = Path(step.feature.dir or "")
    qor_paths = sta_qor_summary_paths(workspace, feature_dir)
    summaries = [
        summary
        for corner, feature_path in qor_paths
        if (summary := read_sta_qor_summary(corner, feature_path)) is not None
    ]
    timing_paths = sta_timing_paths_paths(workspace, feature_dir)
    timing_artifacts = [
        artifact
        for corner, feature_path in timing_paths
        if (artifact := read_sta_timing_paths(corner, feature_path)) is not None
    ]
    if not _save_sta_timing_issues(
        workspace=workspace,
        step=step,
        timing_artifacts=timing_artifacts,
        expected_paths=timing_paths,
        summaries=summaries,
    ):
        return None
    setup_wns = None
    setup_tns = None
    setup_corner = ""
    setup_tns_corner = ""
    hold_wns = None
    hold_tns = None
    hold_corner = ""
    hold_tns_corner = ""
    frequency = None
    frequency_corner = ""
    reg2reg_frequency = None
    reg2reg_frequency_corner = ""
    setup_violation_count = None
    hold_violation_count = None

    for summary in summaries:
        if summary.setup_wns is not None and (setup_wns is None or summary.setup_wns < setup_wns):
            setup_wns = summary.setup_wns
            setup_corner = summary.corner
        if summary.setup_tns is not None and (setup_tns is None or summary.setup_tns < setup_tns):
            setup_tns = summary.setup_tns
            setup_tns_corner = summary.corner
        if summary.hold_wns is not None and (hold_wns is None or summary.hold_wns < hold_wns):
            hold_wns = summary.hold_wns
            hold_corner = summary.corner
        if summary.hold_tns is not None and (hold_tns is None or summary.hold_tns < hold_tns):
            hold_tns = summary.hold_tns
            hold_tns_corner = summary.corner
        if summary.frequency_mhz is not None and (
            frequency is None or summary.frequency_mhz < frequency
        ):
            frequency = summary.frequency_mhz
            frequency_corner = summary.corner
        if summary.reg2reg_frequency_mhz is not None and (
            reg2reg_frequency is None or summary.reg2reg_frequency_mhz < reg2reg_frequency
        ):
            reg2reg_frequency = summary.reg2reg_frequency_mhz
            reg2reg_frequency_corner = summary.corner
    if summaries and len(summaries) == len(qor_paths):
        if all(summary.setup_nvp is not None for summary in summaries):
            setup_violation_count = sum(s.setup_nvp for s in summaries if s.setup_nvp is not None)
        if all(summary.hold_nvp is not None for summary in summaries):
            hold_violation_count = sum(s.hold_nvp for s in summaries if s.hold_nvp is not None)

    _add_number_metric(metrics, "max_WNS", setup_wns)
    _add_number_metric(metrics, "max_TNS", setup_tns)
    _add_number_metric(metrics, "min_WNS", hold_wns)
    _add_number_metric(metrics, "min_TNS", hold_tns)
    _add_number_metric(metrics, "Frequency [MHz]", frequency)
    _add_number_metric(metrics, "Reg2Reg Frequency [MHz]", reg2reg_frequency)
    # Retarget suggestion (calibration.suggested_frequency_mhz): emitted only
    # when the worst setup WNS leaves the over-provision guard band, so an
    # in-band target reports no metric rather than a redundant number. The QoR
    # diagnosis applies the same formula to its calibrated fraction.
    if setup_wns is not None:
        feature_path = getattr(step.feature, "step", None)
        period_ns = target_period_ns(json_read(feature_path)) if feature_path else None
        if period_ns is not None:
            _add_number_metric(
                metrics,
                "Suggested Frequency [MHz]",
                suggested_frequency_mhz(period_ns, setup_wns, OVER_PROVISION_FRACTION),
            )
    metrics["setup_violation_count"] = setup_violation_count
    metrics["hold_violation_count"] = hold_violation_count
    # Only emit DRV totals when every configured corner succeeded and reported a count:
    # missing corner or counter evidence must stay UNKNOWN, never appear clean.
    drv_counts: dict[str, int] = {}
    if summaries and len(summaries) == len(qor_paths):
        for metric_id, counts in (
            (STA_DRV_METRIC_IDS[0], [s.max_transition_violations for s in summaries]),
            (STA_DRV_METRIC_IDS[1], [s.max_capacitance_violations for s in summaries]),
            (STA_DRV_METRIC_IDS[2], [s.max_fanout_violations for s in summaries]),
        ):
            if all(count is not None for count in counts):
                total = sum(count for count in counts if count is not None)
                drv_counts[metric_id] = total
                metrics[metric_id] = total
    metrics["sta_corner_count"] = len(summaries)
    metrics["sta_expected_corner_count"] = len(qor_paths)
    metrics["sta_missing_corner_count"] = len(qor_paths) - len(summaries)
    metrics["sta_corner_scope"] = "all_configured_corners"
    if setup_corner:
        metrics["sta_worst_setup_corner"] = setup_corner
    if setup_tns_corner:
        metrics["sta_worst_setup_tns_corner"] = setup_tns_corner
    if hold_corner:
        metrics["sta_worst_hold_corner"] = hold_corner
    if hold_tns_corner:
        metrics["sta_worst_hold_tns_corner"] = hold_tns_corner
    if frequency_corner:
        metrics["sta_worst_frequency_corner"] = frequency_corner
    if reg2reg_frequency_corner:
        metrics["sta_worst_reg2reg_frequency_corner"] = reg2reg_frequency_corner

    loaded_corners = {summary.corner for summary in summaries}
    expected_corners = [corner for corner, _ in qor_paths]
    signoff_metrics = _sta_signoff_metrics(
        workspace=workspace,
        step=step,
        qor_paths=qor_paths,
        summaries=summaries,
        setup_wns=setup_wns,
        setup_corner=setup_corner,
        setup_tns=setup_tns,
        setup_tns_corner=setup_tns_corner,
        setup_violation_count=setup_violation_count,
        hold_wns=hold_wns,
        hold_corner=hold_corner,
        hold_tns=hold_tns,
        hold_tns_corner=hold_tns_corner,
        hold_violation_count=hold_violation_count,
        frequency=frequency,
        frequency_corner=frequency_corner,
        reg2reg_frequency=reg2reg_frequency,
        reg2reg_frequency_corner=reg2reg_frequency_corner,
        drv_counts=drv_counts,
    )
    corner_contexts = {
        corner["sta_corner"]: {
            key: value
            for key, value in corner.items()
            if key not in {"availability", "reason", "summary_file"}
        }
        for corner in signoff_metrics["corners"]
    }
    metrics["sta_path_group_metrics"] = _sta_path_group_metrics(summaries, corner_contexts)
    if not save_step_feature_facts(
        step,
        "sta",
        {
            "corner_count": metrics["sta_corner_count"],
            "expected_corner_count": metrics["sta_expected_corner_count"],
            "missing_corner_count": metrics["sta_missing_corner_count"],
            "setup_violation_count": setup_violation_count,
            "hold_violation_count": hold_violation_count,
            **drv_counts,
            "loaded_corners": sorted(loaded_corners),
            "missing_corners": [
                corner for corner in expected_corners if corner not in loaded_corners
            ],
            "signoff_metrics": signoff_metrics,
            "modeling_warnings": sta_warnings(step),
        },
    ):
        return None

    return metrics
