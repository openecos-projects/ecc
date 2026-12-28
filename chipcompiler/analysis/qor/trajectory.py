"""Critical path anatomy, stage-by-stage trajectory, and pre-route early warning (V5)."""

from collections.abc import Mapping
from pathlib import Path

from chipcompiler.analysis.qor.calibration import TAU_RUDY_FAIL, clamp01
from chipcompiler.analysis.qor.metric_registry import evidence_steps
from chipcompiler.analysis.qor.metrics_contract import (
    index_metric_records,
    step_metric_ids_unavailable,
)
from chipcompiler.analysis.qor.models import (
    CriticalPathAnatomy,
    PreRouteEarlyWarning,
    StageTrajectory,
    StageTrajectoryPoint,
)
from chipcompiler.analysis.qor.priors import PriorsOverlay
from chipcompiler.analysis.qor.sta import read_sta_timing_paths, sta_timing_paths_paths
from chipcompiler.analysis.qor.triage import PNR_FLOW_STEPS, current_std_ut, density_measurement
from chipcompiler.data.artifacts.names import QOR_METRICS_PATH
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.utility.json import JsonObject, finite_number, json_read
from chipcompiler.utility.path import path_is_within

TRAJECTORY_STEPS: tuple[str, ...] = (
    "synthesis",
    *PNR_FLOW_STEPS,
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
    cell_ratio: float,
    net_ratio: float,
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

    if cell_ratio >= 0.65 and logic_levels >= 10:
        return "logic_dominated"
    if net_ratio >= 0.40:
        return "interconnect_dominated"
    return "balanced"


def extract_critical_path_anatomy(
    workspace,
    directories: StepDirectories,
    flow_states: Mapping[str, str],
    *,
    tclk_ns: float | None = None,
) -> CriticalPathAnatomy | None:
    """Extract worst setup or isolated failing hold path anatomy from persisted STA timing paths."""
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

    worst: dict[str, tuple[float, str, dict]] = {}

    for corner, path in candidates:
        if not path_is_within(path, directories.root):
            continue
        parsed = read_sta_timing_paths(corner, path)
        if parsed is None:
            continue
        for timing_path in parsed.paths:
            kind = timing_path["analysis_type"]
            slack = finite_number(timing_path.get("slack_ns"))
            if slack is not None and (kind not in worst or slack < worst[kind][0]):
                worst[kind] = float(slack), parsed.corner, timing_path

    selected = worst.get("setup")
    hold = worst.get("hold")
    if hold and hold[0] < 0 and (selected is None or selected[0] >= 0):
        selected = hold
    if selected is None:
        return None
    worst_slack, worst_corner, worst_path = selected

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
    cell_ratio = cell_delay_ns / total_data_delay_ns if total_data_delay_ns > 0 else 0.0
    net_ratio = net_delay_ns / total_data_delay_ns if total_data_delay_ns > 0 else 0.0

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
        cell_ratio=cell_ratio,
        net_ratio=net_ratio,
        logic_levels=logic_levels,
        tclk_ns=tclk_ns,
    )

    return CriticalPathAnatomy(
        analysis_type=worst_path["analysis_type"],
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
        cell_delay_pct=round(clamp01(cell_ratio) * 100.0, 4),
        net_delay_pct=round(clamp01(net_ratio) * 100.0, 4),
        is_io_path=is_io_path,
        bottleneck_class=bottleneck_class,
    )


def _step_metric_map(payload: object, step: str) -> dict[str, float]:
    unavailable = step_metric_ids_unavailable(payload, step)
    if unavailable is None:
        return {}
    index = index_metric_records(JsonObject(payload).get_list("metrics"))
    result: dict[str, float] = {}
    for key, item in index.records.items():
        num = finite_number(item.get("value"))
        if num is None or key in index.conflicts or key in unavailable:
            continue
        if (
            key == "effective_std_cell_utilization"
            and density_measurement(step, item.get("scope"), item.get("unit"), num) is None
        ):
            continue
        result[key] = float(num)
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

    for step in evidence_steps(TRAJECTORY_STEPS, flow_states):
        if flow_states.get(step) != StateEnum.Success.value:
            continue
        cache = directories.path(step) / QOR_METRICS_PATH
        if not path_is_within(cache, workspace_root) or not cache.is_file():
            continue
        metric_map = _step_metric_map(json_read(cache), step)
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

        # Requested core utilization and post-filler occupancy are different quantities.
        std_ut = metric_map.get("effective_std_cell_utilization")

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


def evaluate_pre_route_early_warning(
    inputs,
    bundle,
    priors: PriorsOverlay | None = None,
) -> PreRouteEarlyWarning:
    """Preserve calibrated risk observations without authorizing early termination."""
    overlay = priors or getattr(inputs, "priors", None) or PriorsOverlay()
    reasons: list[str] = []
    if not bundle.post_route and inputs.step_state("routing") != StateEnum.Success:
        std_ut = current_std_ut(inputs, bundle)
        if std_ut is not None:
            if std_ut > overlay.std_ut_guard:
                reasons.append(f"std_ut {std_ut:.3f} exceeds guard {overlay.std_ut_guard:.3f}")
            elif std_ut >= overlay.watch_std_ut:
                reasons.append(
                    f"std_ut {std_ut:.3f} reached watch threshold {overlay.watch_std_ut:.3f}"
                )

        congestion = bundle.congestion_severity
        if congestion is None:
            congestion = bundle.place_congestion_severity
        if congestion is not None and congestion > overlay.congestion_limit:
            reasons.append(
                f"congestion severity {congestion:.3f} exceeds limit {overlay.congestion_limit:.3f}"
            )
        setup = inputs.value("sta_setup_wns")
        if setup is None and inputs.stage_trajectory is not None:
            setup = next(
                (
                    p.setup_wns_ns
                    for p in reversed(inputs.stage_trajectory.points)
                    if p.setup_wns_ns is not None
                ),
                None,
            )
        tclk = inputs.tclk_ns
        if (
            setup is not None
            and tclk
            and tclk > 0
            and setup < overlay.setup_wns_period_ratio_guard * tclk
        ):
            reasons.append(
                f"setup WNS {setup:.3f} ns ({setup / tclk:.1%} of Tclk) breaches "
                f"guard {overlay.setup_wns_period_ratio_guard:.0%}"
            )

    return PreRouteEarlyWarning(
        triggered=bool(reasons),
        severity="WATCH" if reasons else "NONE",
        reasons=reasons,
        std_ut_guard=overlay.std_ut_guard,
        congestion_limit=overlay.congestion_limit,
        setup_wns_period_ratio_guard=overlay.setup_wns_period_ratio_guard,
        recommended_action=(
            "Continue routing and check measured overflow, final DRC, LVS and timing."
            if reasons
            else None
        ),
    )
