"""Critical path anatomy, stage-by-stage trajectory, and pre-route early warning (V5)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from chipcompiler.analysis.qor.calibration import TAU_RUDY_FAIL, clamp01
from chipcompiler.analysis.qor.models import (
    CriticalPathAnatomy,
    PreRouteEarlyWarning,
    StageTrajectory,
    StageTrajectoryPoint,
)
from chipcompiler.analysis.qor.priors import PriorsOverlay
from chipcompiler.analysis.qor.sta import read_sta_timing_paths, sta_timing_paths_paths
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.utility.json import finite_number, json_read
from chipcompiler.utility.path import path_is_within

TRAJECTORY_STEPS: tuple[str, ...] = (
    "synthesis",
    "pre_floorplan",
    "post_floorplan",
    "placement",
    "cts",
    "timing_optimization",
    "routing",
    "filler",
    "sta",
)

# Filler and post-filler steps include physical filler cells in std_cell_count,
# so logic cell growth tracking stops before filler.
_POST_FILLER_STEPS = frozenset({"filler", "sta"})


def _is_buffer_or_inverter(cell_name: str) -> bool:
    upper = cell_name.upper()
    return "BUF" in upper or "INV" in upper


def _classify_path_bottleneck(
    *,
    is_io_path: bool,
    start_point: str,
    end_point: str,
    arrival_ns: float | None,
    required_ns: float | None,
    launch_clk_ns: float,
    capture_clk_ns: float,
    first_stage_arrival_ns: float | None,
    total_data_delay_ns: float,
    cell_delay_pct: float,
    net_delay_pct: float,
    logic_levels: int,
    tclk_ns: float | None,
) -> str:
    if is_io_path:
        ext_heavy = False
        if ":" not in start_point:
            first_arr = first_stage_arrival_ns if first_stage_arrival_ns is not None else 0.0
            ext_in = max(0.0, first_arr - launch_clk_ns)
            if arrival_ns is not None and arrival_ns > launch_clk_ns:
                if ext_in >= 0.30 * (arrival_ns - launch_clk_ns):
                    ext_heavy = True
            elif total_data_delay_ns > 0 and ext_in >= 0.30 * (ext_in + total_data_delay_ns):
                ext_heavy = True
        if ":" not in end_point and required_ns is not None:
            if tclk_ns is not None and tclk_ns > 0:
                ext_out = max(0.0, tclk_ns + capture_clk_ns - required_ns)
                if ext_out >= 0.30 * tclk_ns:
                    ext_heavy = True
            elif (
                arrival_ns is not None
                and total_data_delay_ns > 0
                and arrival_ns - launch_clk_ns > total_data_delay_ns * 1.35
            ):
                ext_heavy = True
        if ext_heavy:
            return "io_constrained"

    if cell_delay_pct >= 0.65 and logic_levels >= 10:
        return "logic_dominated"
    if net_delay_pct >= 0.40:
        return "interconnect_dominated"
    return "balanced"


def extract_critical_path_anatomy(
    workspace,
    directories: StepDirectories,
    flow_states: Mapping[str, str],
    *,
    tclk_ns: float | None = None,
) -> CriticalPathAnatomy | None:
    """Extract worst-setup critical path anatomy from persisted STA timing paths."""
    if flow_states.get(StepEnum.STA.value) != StateEnum.Success.value:
        return None
    feature_root = directories.path(StepEnum.STA.value) / "feature"
    if not path_is_within(feature_root, directories.root) or not feature_root.is_dir():
        return None

    candidates = sta_timing_paths_paths(workspace, feature_root) if workspace is not None else []
    if not candidates:
        candidates = [
            (path.parent.relative_to(feature_root).as_posix(), path)
            for path in sorted(feature_root.glob("*/*/timing_paths.json"))
        ]

    worst_corner: str | None = None
    worst_path: dict | None = None
    worst_slack: float | None = None

    for corner, path in candidates:
        if not path_is_within(path, directories.root):
            continue
        parsed = read_sta_timing_paths(corner, path)
        if parsed is None:
            continue
        for timing_path in parsed.paths:
            if timing_path.get("analysis_type") != "setup":
                continue
            slack = finite_number(timing_path.get("slack_ns"))
            if slack is None:
                continue
            if worst_slack is None or slack < worst_slack:
                worst_slack = float(slack)
                worst_corner = parsed.corner
                worst_path = timing_path

    if worst_path is None or worst_corner is None or worst_slack is None:
        return None

    stages = worst_path.get("stages") or []
    cell_stages = [stage for stage in stages if stage.get("kind") == "cell_arc"]
    net_stages = [stage for stage in stages if stage.get("kind") == "net_arc"]

    logic_levels = len(cell_stages)
    buffer_count = sum(1 for stage in cell_stages if _is_buffer_or_inverter(stage.get("cell", "")))
    cell_delay_ns = sum(
        float(val)
        for stage in cell_stages
        if (val := finite_number(stage.get("incremental_delay_ns"))) is not None
    )
    net_delay_ns = sum(
        float(val)
        for stage in net_stages
        if (val := finite_number(stage.get("incremental_delay_ns"))) is not None
    )
    total_data_delay_ns = cell_delay_ns + net_delay_ns
    cell_delay_pct = cell_delay_ns / total_data_delay_ns if total_data_delay_ns > 0 else 0.0
    net_delay_pct = net_delay_ns / total_data_delay_ns if total_data_delay_ns > 0 else 0.0

    start_point = str(worst_path.get("start_point") or "")
    end_point = str(worst_path.get("end_point") or "")
    is_io_path = (":" not in start_point) or (":" not in end_point)

    arrival_raw = finite_number(worst_path.get("arrival_ns"))
    required_raw = finite_number(worst_path.get("required_ns"))
    arrival_ns = float(arrival_raw) if arrival_raw is not None else None
    required_ns = float(required_raw) if required_raw is not None else None
    launch_clk = finite_number(worst_path.get("launch_clock_network_delay_ns"))
    capture_clk = finite_number(worst_path.get("capture_clock_network_delay_ns"))
    first_stage_arr = finite_number(stages[0].get("arrival_ns")) if stages else None

    bottleneck_class = _classify_path_bottleneck(
        is_io_path=is_io_path,
        start_point=start_point,
        end_point=end_point,
        arrival_ns=arrival_ns,
        required_ns=required_ns,
        launch_clk_ns=float(launch_clk) if launch_clk is not None else 0.0,
        capture_clk_ns=float(capture_clk) if capture_clk is not None else 0.0,
        first_stage_arrival_ns=float(first_stage_arr) if first_stage_arr is not None else None,
        total_data_delay_ns=total_data_delay_ns,
        cell_delay_pct=cell_delay_pct,
        net_delay_pct=net_delay_pct,
        logic_levels=logic_levels,
        tclk_ns=tclk_ns,
    )

    return CriticalPathAnatomy(
        analysis_type="setup",
        worst_corner=worst_corner,
        path_id=str(worst_path.get("path_id") or ""),
        path_group=str(worst_path.get("path_group") or ""),
        start_point=start_point,
        end_point=end_point,
        slack_ns=worst_slack,
        arrival_ns=arrival_ns,
        required_ns=required_ns,
        logic_levels=logic_levels,
        buffer_count=buffer_count,
        cell_delay_ns=cell_delay_ns,
        net_delay_ns=net_delay_ns,
        total_data_delay_ns=total_data_delay_ns,
        cell_delay_pct=cell_delay_pct,
        net_delay_pct=net_delay_pct,
        is_io_path=is_io_path,
        bottleneck_class=bottleneck_class,
    )


def _step_metric_map(payload: object) -> dict[str, float]:
    if not isinstance(payload, dict):
        return {}
    metrics = payload.get("metrics")
    if not isinstance(metrics, list):
        return {}
    result: dict[str, float] = {}
    for item in metrics:
        if not isinstance(item, dict):
            continue
        metric_id = item.get("id")
        num = finite_number(item.get("value"))
        if isinstance(metric_id, str) and metric_id and num is not None:
            result[metric_id] = float(num)
    return result


def _step_congestion_proxy(metric_map: Mapping[str, float]) -> float | None:
    terms = []
    rudy = metric_map.get("place_rudy_utilization_max")
    if rudy is not None:
        terms.append(clamp01(rudy / TAU_RUDY_FAIL))
    egr_total = metric_map.get("place_congestion_egr_overflow_total")
    if egr_total is not None:
        terms.append(clamp01(egr_total / 100.0))
    egr_max = metric_map.get("place_congestion_egr_overflow_max")
    if egr_max is not None:
        terms.append(0.6 * clamp01((egr_max - 2.0) / 20.0))
    la = metric_map.get("route_la_total_overflow")
    if la is not None:
        terms.append(clamp01(la / 100.0))
    dr = metric_map.get("route_dr_total_violation_count")
    if dr is not None and dr > 0:
        terms.append(clamp01(0.2 + 0.15 * min(dr, 50.0) / 10.0))
    return max(terms) if terms else None


def extract_stage_trajectory(
    workspace_root: Path,
    directories: StepDirectories,
    flow_states: Mapping[str, str],
) -> StageTrajectory | None:
    """Build cross-stage growth, utilization, and timing trajectory from per-step metrics."""
    points: list[StageTrajectoryPoint] = []
    synth_cells: int | None = None

    for step in TRAJECTORY_STEPS:
        if flow_states.get(step) != StateEnum.Success.value:
            continue
        cache = directories.path(step) / "analysis" / "qor_metrics.json"
        if not path_is_within(cache, workspace_root) or not cache.is_file():
            continue
        metric_map = _step_metric_map(json_read(cache))
        if not metric_map:
            continue

        cell_count: int | None = None
        if step == "synthesis":
            raw_cells = metric_map.get("synthesis_cell_count")
            if raw_cells is not None and raw_cells > 0:
                cell_count = int(round(raw_cells))
                synth_cells = cell_count
        elif step not in _POST_FILLER_STEPS:
            raw_cells = metric_map.get("std_cell_count")
            if raw_cells is None:
                raw_cells = metric_map.get("instance_count")
            if raw_cells is not None and raw_cells > 0:
                cell_count = int(round(raw_cells))

        cell_growth: float | None = None
        if cell_count is not None and synth_cells and synth_cells > 0:
            cell_growth = cell_count / synth_cells

        std_ut = metric_map.get("effective_std_cell_utilization")
        if std_ut is None:
            std_ut = metric_map.get("core_utilization")

        setup_wns = metric_map.get("sta_setup_wns")
        if setup_wns is None:
            setup_wns = metric_map.get("setup_wns")
        hold_wns = metric_map.get("sta_hold_wns")
        if hold_wns is None:
            hold_wns = metric_map.get("hold_wns")

        cong = _step_congestion_proxy(metric_map)

        if all(v is None for v in (cell_count, std_ut, setup_wns, hold_wns, cong)):
            continue

        points.append(
            StageTrajectoryPoint(
                step=step,
                cell_count=cell_count,
                cell_growth_vs_synth=cell_growth,
                std_ut=std_ut,
                setup_wns_ns=setup_wns,
                hold_wns_ns=hold_wns,
                congestion_severity=cong,
            )
        )

    if not points:
        return None

    growth_points = [
        (pt.step, pt.cell_growth_vs_synth) for pt in points if pt.cell_growth_vs_synth is not None
    ]
    final_growth = growth_points[-1][1] if growth_points else None
    sharpest_step: str | None = None
    sharpest_delta: float | None = None
    for idx in range(1, len(growth_points)):
        prev_growth = growth_points[idx - 1][1]
        step_name, curr_growth = growth_points[idx]
        delta = curr_growth - prev_growth
        if delta > 0 and (sharpest_delta is None or delta > sharpest_delta):
            sharpest_delta = delta
            sharpest_step = step_name

    return StageTrajectory(
        points=points,
        final_cell_growth=final_growth,
        sharpest_growth_step=sharpest_step,
        sharpest_growth_delta=sharpest_delta,
    )


def _latest_std_ut(inputs, bundle) -> float | None:
    val = inputs.value("effective_std_cell_utilization")
    if val is not None:
        return val
    traj = getattr(inputs, "stage_trajectory", None)
    if traj is not None:
        for point in reversed(traj.points):
            if point.std_ut is not None:
                return point.std_ut
    if bundle.std_cell_utilization is not None:
        return bundle.std_cell_utilization
    return inputs.value("core_utilization")


def evaluate_pre_route_early_warning(
    inputs,
    bundle,
    priors: PriorsOverlay | None = None,
) -> PreRouteEarlyWarning:
    """Evaluate calibrated pre-route early-warning / prune gates."""
    overlay = priors if priors is not None else getattr(inputs, "priors", None) or PriorsOverlay()

    # Terminal evidence must never cause a pre-route prune action on a finished run.
    if bundle.post_route or inputs.step_state("routing") == StateEnum.Success.value:
        return PreRouteEarlyWarning(
            triggered=False,
            severity="NONE",
            reasons=[],
            std_ut_guard=overlay.std_ut_guard,
            congestion_limit=overlay.congestion_limit,
            setup_wns_period_ratio_guard=overlay.setup_wns_period_ratio_guard,
        )

    std_ut = _latest_std_ut(inputs, bundle)
    congestion = (
        bundle.congestion_severity
        if bundle.congestion_severity is not None
        else bundle.place_congestion_severity
    )
    setup_wns = inputs.value("sta_setup_wns")
    if setup_wns is None:
        traj = getattr(inputs, "stage_trajectory", None)
        if traj is not None:
            for point in reversed(traj.points):
                if point.setup_wns_ns is not None:
                    setup_wns = point.setup_wns_ns
                    break
    tclk = inputs.tclk_ns

    prune_reasons: list[str] = []
    watch_reasons: list[str] = []
    density_triggered = False

    if std_ut is not None:
        if std_ut > overlay.std_ut_guard:
            prune_reasons.append(
                f"std_ut {std_ut:.3f} exceeds prune guard {overlay.std_ut_guard:.3f}"
            )
            density_triggered = True
        elif std_ut >= overlay.watch_std_ut:
            watch_reasons.append(
                f"std_ut {std_ut:.3f} reached watch threshold {overlay.watch_std_ut:.3f} "
                f"(cliff at {overlay.cliff_std_ut:.3f})"
            )
            density_triggered = True

    if congestion is not None and congestion > overlay.congestion_limit:
        prune_reasons.append(
            f"congestion severity {congestion:.3f} exceeds limit {overlay.congestion_limit:.3f}"
        )
        density_triggered = True

    if setup_wns is not None and tclk is not None and tclk > 0:
        threshold_ns = overlay.setup_wns_period_ratio_guard * tclk
        if setup_wns < threshold_ns:
            prune_reasons.append(
                f"setup WNS {setup_wns:.3f} ns ({setup_wns / tclk:.1%} of Tclk) breaches "
                f"guard {overlay.setup_wns_period_ratio_guard:.0%}"
            )

    if prune_reasons:
        if density_triggered:
            action = (
                "Prune candidate early: lower floorplan.core_util and enable "
                "routability-driven placement before retrying from pre_floorplan."
            )
            rerun_step = "pre_floorplan"
        else:
            action = (
                "Prune candidate early: setup shortfall exceeds calibrated period-ratio guard; "
                "review critical path anatomy or adjust floorplan/synthesis strategy."
            )
            rerun_step = "pre_floorplan"
        return PreRouteEarlyWarning(
            triggered=True,
            severity="PRUNE",
            reasons=prune_reasons,
            std_ut_guard=overlay.std_ut_guard,
            congestion_limit=overlay.congestion_limit,
            setup_wns_period_ratio_guard=overlay.setup_wns_period_ratio_guard,
            recommended_action=action,
            rerun_from_step=rerun_step,
        )

    if watch_reasons:
        return PreRouteEarlyWarning(
            triggered=True,
            severity="WATCH",
            reasons=watch_reasons,
            std_ut_guard=overlay.std_ut_guard,
            congestion_limit=overlay.congestion_limit,
            setup_wns_period_ratio_guard=overlay.setup_wns_period_ratio_guard,
            recommended_action=(
                "Density is entering the routing-cliff watch zone; lower floorplan.core_util "
                "by 0.05-0.10 if DRC or timing degrades."
            ),
            rerun_from_step="pre_floorplan",
        )

    return PreRouteEarlyWarning(
        triggered=False,
        severity="NONE",
        reasons=[],
        std_ut_guard=overlay.std_ut_guard,
        congestion_limit=overlay.congestion_limit,
        setup_wns_period_ratio_guard=overlay.setup_wns_period_ratio_guard,
    )
