"""Workspace reader for the QoR engine.

Reads only persisted artifacts; it never mutates workspace state and
never treats a missing report as zero. Steps count toward analysis only
when their ledger state is Success — invalidation keeps old outputs on
disk, and stale suffixes must not report obsolete metrics as current.
"""

import dataclasses
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from chipcompiler.analysis.qor import artifacts
from chipcompiler.analysis.qor.calibration import (
    CalibrationConfig,
    apply_priors_to_calibration,
    resolve_calibration,
)
from chipcompiler.analysis.qor.gate_catalog import gate_metric_ids
from chipcompiler.analysis.qor.metric_registry import SCORED_STEP_VALUES, metric_range_violation
from chipcompiler.analysis.qor.metrics_contract import index_metric_records
from chipcompiler.analysis.qor.models import CriticalPathAnatomy, StageTrajectory
from chipcompiler.analysis.qor.power import (
    read_power_step_summary_json,
    read_sta_power_summary_json,
)
from chipcompiler.analysis.qor.priors import PriorsOverlay, load_priors_overlay
from chipcompiler.analysis.qor.sta import configured_sta_artifact_directories, read_sta_qor_summary
from chipcompiler.analysis.qor.trajectory import (
    extract_critical_path_anatomy,
    extract_stage_trajectory,
)
from chipcompiler.data.artifacts.names import POST_SYNTHESIS_STA_CORNER, STA_POWER_SUMMARY_FILENAME
from chipcompiler.data.artifacts.power import power_step_path
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.flow.policy import is_skipped_record
from chipcompiler.data.flow.selection import resolve_no_clock
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.data.workspace.sdc import NO_CLOCK_FREQUENCY_MHZ
from chipcompiler.utility.json import JsonObject, finite_number, json_read
from chipcompiler.utility.path import path_is_within

_ROLE_PRIORITY = {"final": 0, "gate": 1, "trend": 2, "none": 3}


@dataclasses.dataclass
class MetricRecord:
    metric_id: str
    value: float
    unit: str
    step: str  # step enum value
    project_role: str
    corner: str | None
    source: dict
    scope: str | None = None
    endpoint_population: float | None = None


@dataclasses.dataclass(frozen=True)
class CornerSlack:
    corner: str
    setup_ws: float
    hold_ws: float | None
    setup_nvp: int | None
    hold_nvp: int | None


@dataclasses.dataclass
class QorInputs:
    design: str = ""
    workspace_path: str = ""
    flow_states: dict = dataclasses.field(default_factory=dict)
    metrics: dict[str, MetricRecord] = dataclasses.field(default_factory=dict)
    analyzed_steps: list = dataclasses.field(default_factory=list)
    parse_failures: int = 0
    invalid_selector_count: int = 0
    metric_integrity_failures: int = 0
    corners: list[CornerSlack] = dataclasses.field(default_factory=list)
    sta_corner_parse_failures: int = 0
    sta_expected_corners: float | None = None
    rcx_spef_count: float | None = None
    rcx_expected_spef: float | None = None
    power_total_uw: float | None = None
    power_source_path: str | None = None
    power_source_kind: str | None = None
    power_corner: str | None = None
    sta_setup_only: bool = False
    tclk_ns: float | None = None
    profile: str = "balanced"
    power_budget_uw: float | None = None
    config_warnings: list = dataclasses.field(default_factory=list)
    # Global-route union overflow grid read from the persisted placement
    # ``place_map_metrics`` detail record: total GCell count, GCells with
    # positive overflow, and source path.
    egr_gcell_count: int | None = None
    egr_overflowed_gcell_count: int | None = None
    egr_grid_source_path: str | None = None

    calibration: CalibrationConfig = CalibrationConfig()
    calibration_preset: str = "default"
    power_baseline_uw: float | None = None
    power_budget_source: str = "none"  # user_budget | user_baseline | none
    core_egr: artifacts.CoreEgrFacts | None = None
    layout_route: artifacts.LayoutRouteFacts | None = None
    emir: artifacts.EmirFacts | None = None
    clock_skew: artifacts.ClockSkewFacts | None = None
    priors: PriorsOverlay = dataclasses.field(default_factory=PriorsOverlay)
    skipped_steps: frozenset[str] = frozenset()
    lec_status: str | None = None
    lec_reason: str | None = None
    is_mpc66: bool = False
    current_hold_margin: float = 0.10
    current_core_util_param: float | None = None
    current_cts_max_fanout: int | None = None
    lvt_active: bool = False
    critical_path_anatomy: CriticalPathAnatomy | None = None
    stage_trajectory: StageTrajectory | None = None

    def value(self, metric_id: str) -> float | None:
        record = self.metrics.get(metric_id)
        return record.value if record is not None else None

    def source_path(self, metric_id):
        record = self.metrics.get(metric_id)
        if record is None or not isinstance(record.source, dict):
            return ""
        return str(record.source.get("path", ""))

    def step_state(self, step_value):
        return self.flow_states.get(step_value)


def _flow_records(workspace, workspace_root: Path) -> list[FlowStepEntry]:
    flow = getattr(workspace, "flow", None)
    data = getattr(flow, "data", None)
    if not isinstance(data, dict) or not data:
        # load_workspace leaves flow.data empty; the persisted ledger is the
        # source of truth and enforces the current schema.
        from chipcompiler.data.flow.document import load_flow_document

        path = workspace_root / "home/flow.json"
        data = load_flow_document(path) if path_is_within(path, workspace_root) else {}
    steps = data.get("steps") if isinstance(data, dict) else None
    if not isinstance(steps, list):
        return []
    return [
        cast(FlowStepEntry, raw)
        for raw in steps
        if isinstance(raw, dict) and isinstance(raw.get("name"), str)
    ]


def _flow_states(records: list[FlowStepEntry]) -> dict:
    states = {}
    for raw in records:
        state = raw.get("state")
        states[raw["name"]] = state if isinstance(state, str) else ""
    return states


def _parameters(workspace, workspace_root: Path) -> dict:
    parameters = getattr(getattr(workspace, "parameters", None), "data", None)
    if isinstance(parameters, dict):
        return parameters
    from chipcompiler.data.workspace.config import load_workspace_config

    try:
        if path_is_within(workspace_root / "home/params.toml", workspace_root):
            return load_workspace_config(workspace_root)
        return {}
    except (OSError, ValueError):
        return {}


def _payload_metrics(payload: dict) -> list:
    if not isinstance(payload, dict):
        return []
    if payload.get("schema_version") != 3 or not isinstance(payload.get("metrics"), list):
        return []
    return [raw for raw in payload["metrics"] if isinstance(raw, dict)]


# Evidence may be written a moment after the cached metrics; allow clock/fs granularity.
_EVIDENCE_MTIME_TOLERANCE_S = 2.0


def _evidence_problem(step_dir: Path, cache: Path, raw: dict) -> str | None:
    """Why a gate metric's evidence artifact cannot back the cached value, or None.

    The artifact is the metric's own ``source.path`` (relative to the step
    directory). It must still exist and must not be newer than the cache.
    """
    source = raw.get("source")
    rel = source.get("path") if isinstance(source, dict) else None
    if not isinstance(rel, str) or not rel:
        return "no evidence path recorded"
    if "\x00" in rel or Path(rel).is_absolute():
        return f"invalid evidence path: {rel}"
    artifact = step_dir / rel
    if not path_is_within(artifact, step_dir):
        return f"invalid evidence path: {rel}"
    if not artifact.is_file():
        return f"evidence artifact missing: {artifact}"
    try:
        artifact_mtime = artifact.stat().st_mtime
        cache_mtime = cache.stat().st_mtime
    except OSError:
        return f"evidence artifact missing: {artifact}"
    if artifact_mtime > cache_mtime + _EVIDENCE_MTIME_TOLERANCE_S:
        return f"evidence artifact newer than cached metrics (stale cache): {artifact}"
    if isinstance(source, dict) and "dbu_source" in source:
        dbu = source["dbu_source"]
        if not isinstance(dbu, dict) or dbu.get("selector") != "/Design Layout/design_dbu":
            return "invalid DBU source"
        secondary = _evidence_problem(step_dir, cache, {"source": {"path": dbu.get("path")}})
        if secondary:
            return secondary
        db = json_read(step_dir / dbu["path"])
        layout = db.get("Design Layout") if isinstance(db, dict) else None
        divisor = layout.get("design_dbu") if isinstance(layout, dict) else None
        if (
            not isinstance(divisor, (float, int))
            or isinstance(divisor, bool)
            or divisor <= 0
            or not float(divisor).is_integer()
            or source.get("scale_to_um") != 1 / divisor
        ):
            return "stale DBU conversion"
    if (
        raw.get("id") == "lvs_count"
        and isinstance(source, dict)
        and source.get("kind") == "feature"
    ):
        from chipcompiler.analysis.qor.physical import lvs_count

        payload = json_read(artifact)
        measured = lvs_count(payload) if isinstance(payload, dict) else None
        if (
            isinstance(raw.get("value"), bool)
            or measured is None
            or measured != (raw.get("value"), source.get("selector"))
        ):
            return f"LVS evidence does not match the cached count and selector: {artifact}"
    return None


def _drop_unverified_gate_metrics(
    step_dir: Path, cache: Path, records: list, warnings: list
) -> list:
    """Remove gate metrics whose evidence is gone or changed; their gates become UNKNOWN."""
    gate_ids = gate_metric_ids()
    kept = []
    for raw in records:
        source = raw.get("source")
        gate = raw.get("id") in gate_ids
        check = gate or (isinstance(source, dict) and "dbu_source" in source)
        problem = _evidence_problem(step_dir, cache, raw) if check else None
        if problem is None:
            kept.append(raw)
        else:
            reason = "gate is UNKNOWN" if gate else "metric omitted"
            warnings.append(f"{raw.get('id')}: {problem}; {reason}")
    return kept


def _select_metrics(step_payloads: list, warnings: list | None = None) -> tuple[dict, int]:
    """Project-level selection: final > gate > trend, later step wins.

    Records outside the registry's physical range are dropped (the metric
    becomes UNKNOWN downstream) and reported through ``warnings``.
    Two records with the same metric id inside a step payload are duplicates.
    Identical duplicates are harmless; conflicting ones within the step leave
    that metric unknown unless a later step supplies a higher-ranked record,
    matching ``QorMetrics`` in the step runners.

    Return the selected metrics and the number of distinct range failures plus
    unresolved metric conflicts. Human-readable warnings are display-only.
    """
    selected: dict[str, tuple[tuple[int, int], MetricRecord | None]] = {}
    conflicted: dict = {}
    range_failures: set[tuple[str, float]] = set()
    for index, (step_value, records) in enumerate(step_payloads):
        step_conflicts = index_metric_records(records).conflicts
        step_candidates: dict[str, tuple[tuple[int, int], MetricRecord | None]] = {}
        for raw in records:
            metric_id = raw.get("id")
            num = finite_number(raw.get("value"))
            if not isinstance(metric_id, str) or not metric_id or num is None:
                continue
            value = float(num)
            violation = metric_range_violation(metric_id, value)
            if violation is not None:
                range_failures.add((metric_id, value))
                message = (
                    f"{metric_id}={raw.get('value')!r} is out of range ({violation}); "
                    "metric treated as UNKNOWN"
                )
                if warnings is not None and message not in warnings:
                    warnings.append(message)
            role = raw.get("project_role")
            if not isinstance(role, str) or role not in _ROLE_PRIORITY or role == "none":
                continue
            candidate: MetricRecord | None
            if violation is not None:
                candidate = None
            else:
                fields = JsonObject(raw)
                ep = finite_number(raw.get("endpoint_population"))
                candidate = MetricRecord(
                    metric_id=metric_id,
                    value=value,
                    unit=fields.get_str("unit"),
                    step=step_value,
                    project_role=role,
                    corner=fields.get_str("corner", None),
                    source=dict(fields.get_obj("source")),
                    scope=fields.get_str("scope", None),
                    endpoint_population=float(ep) if ep is not None else None,
                )
            rank = (_ROLE_PRIORITY[role], -index)
            best = step_candidates.get(metric_id)
            if best is None or rank < best[0] or (rank == best[0] and candidate is None):
                step_candidates[metric_id] = (rank, candidate)

        for metric_id, (rank, candidate) in step_candidates.items():
            current = selected.get(metric_id)
            if current is None or rank < current[0]:
                selected[metric_id] = (rank, candidate)
                if metric_id in step_conflicts:
                    conflicted[metric_id] = (step_value, *step_conflicts[metric_id])
                else:
                    conflicted.pop(metric_id, None)
    for metric_id, (step_value, first, other) in conflicted.items():
        del selected[metric_id]
        if warnings is not None:
            warnings.append(
                f"duplicate conflicting records for {metric_id} in {step_value} "
                f"({first} vs {other}); metric treated as UNKNOWN"
            )
    metrics = {
        metric_id: rank_record[1]
        for metric_id, rank_record in selected.items()
        if rank_record[1] is not None
    }
    return metrics, len(range_failures) + len(conflicted)


def _corner_slack(
    workspace, directories: StepDirectories, flow_states: dict
) -> tuple[list, bool, int]:
    if flow_states.get(StepEnum.STA.value) != StateEnum.Success.value:
        return [], False, 0
    corners = []
    feature_root = directories.path(StepEnum.STA.value) / "feature"
    if not path_is_within(feature_root, directories.root) or not feature_root.is_dir():
        return corners, False, 0

    config = JsonObject(getattr(workspace, "config", None)).get(StepEnum.STA.value)
    if config and (
        not isinstance(config, (str, Path)) or not path_is_within(Path(config), directories.root)
    ):
        return corners, False, 1
    configured = configured_sta_artifact_directories(workspace, feature_root)
    if configured:
        candidates = [(label, path / "qor_summary.json") for label, path in configured]
    else:
        # Test stand-ins may omit workspace.config. Real workspaces are always
        # constrained by configured STA directories above.
        candidates = [
            (path.parts[-3], path) for path in sorted(feature_root.glob("*/*/qor_summary.json"))
        ]

    setup_only = False
    parse_failures = 0
    for corner, path in candidates:
        if not path_is_within(path, directories.root):
            parse_failures += 1
            continue
        summary = read_sta_qor_summary(corner, path, require_hold=False)
        if summary is None:
            if path.is_file():
                parse_failures += 1
            continue
        setup_only = setup_only or summary.hold_wns is None
        corners.append(
            CornerSlack(
                corner=summary.corner,
                setup_ws=summary.setup_wns,
                hold_ws=summary.hold_wns,
                setup_nvp=summary.setup_nvp,
                hold_nvp=summary.hold_nvp,
            )
        )
    return corners, setup_only, parse_failures


def _power_summary(workspace, directories: StepDirectories, flow_states: dict):
    """Select signoff power from the current power_analysis or synthesis artifact."""
    power_state = flow_states.get(StepEnum.POWER_ANALYSIS.value)
    if power_state == StateEnum.Success.value:
        power_directory = directories.path(StepEnum.POWER_ANALYSIS.value)
        feature_dir = power_directory / "feature"
        path = power_step_path(feature_dir)
        summary = (
            read_power_step_summary_json(path) if path_is_within(path, directories.root) else None
        )
        if summary is not None:
            return (
                summary.dynamic_uw + summary.leakage_uw,
                path,
                "signoff",
                StepEnum.POWER_ANALYSIS.value,
            )

    if flow_states.get(StepEnum.SYNTHESIS.value) == StateEnum.Success.value:
        path = (
            directories.path(StepEnum.SYNTHESIS.value)
            / "feature"
            / POST_SYNTHESIS_STA_CORNER
            / STA_POWER_SUMMARY_FILENAME
        )
        summary = (
            read_sta_power_summary_json(path) if path_is_within(path, directories.root) else None
        )
        if summary is not None:
            return (
                summary.dynamic_uw + summary.leakage_uw,
                path,
                "synthesis",
                POST_SYNTHESIS_STA_CORNER,
            )
    return None, None, None, None


def _egr_overflow_grid(placement_payload: dict | None) -> tuple[int | None, int | None, str | None]:
    """Read ``(total_gcells, overflowed_gcells, source_path)`` from placement details.

    Consumes the ``place_map_metrics`` detail record already computed and persisted
    by the placement metric extractor (``group="congestion"``, ``metric="egr"``,
    ``direction="union"``). Returns ``(None, None, None)`` when absent, unavailable,
    or invalid.
    """
    empty: tuple[int | None, int | None, str | None] = (None, None, None)
    if not isinstance(placement_payload, dict):
        return empty
    details = placement_payload.get("details")
    if not isinstance(details, list):
        return empty

    detail = next(
        (
            item
            for item in details
            if isinstance(item, dict) and item.get("id") == "place_map_metrics"
        ),
        None,
    )
    if not isinstance(detail, dict):
        return empty
    summary = detail.get("summary")
    maps = summary.get("maps") if isinstance(summary, dict) else None
    if not isinstance(maps, list):
        return empty

    record = next(
        (
            item
            for item in maps
            if isinstance(item, dict)
            and item.get("group") == "congestion"
            and item.get("metric") == "egr"
            and item.get("direction") == "union"
        ),
        None,
    )
    if not isinstance(record, dict) or record.get("available") is not True:
        return empty

    total = record.get("value_count")
    overflowed = record.get("nonzero_count")
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        return empty
    if (
        isinstance(overflowed, bool)
        or not isinstance(overflowed, int)
        or not 0 <= overflowed <= total
    ):
        return empty

    source_file = record.get("source_file")
    feature_source = detail.get("feature_source")
    feature_path = feature_source.get("path") if isinstance(feature_source, dict) else None
    if isinstance(source_file, str) and source_file:
        source = source_file
    elif isinstance(feature_path, str) and feature_path:
        source = feature_path
    else:
        source = None
    return total, overflowed, source


def _is_no_clock_parameters(parameters: dict) -> bool:
    raw_flow = parameters.get("_flow")
    flow_config = raw_flow if isinstance(raw_flow, Mapping) else None
    materials = parameters if ("clock" in parameters or "clock_port" in parameters) else None
    try:
        return resolve_no_clock(flow_config, materials=materials).enabled
    except ValueError:
        return False


def _resolve_parameters(parameters: dict, warnings: list) -> tuple:
    """Resolve (tclk_ns, profile, power_budget_uw) from flat parameters."""
    tclk_ns = None
    frequency_max = parameters.get("frequency_max")
    no_clock_enabled = _is_no_clock_parameters(parameters)
    if frequency_max is not None:
        freq = finite_number(frequency_max)
        if freq is not None and freq > 0:
            tclk_ns = 1000.0 / float(freq)
        elif no_clock_enabled and freq == 0:
            tclk_ns = 1000.0 / NO_CLOCK_FREQUENCY_MHZ
        elif isinstance(frequency_max, (int, float)) and not isinstance(frequency_max, bool):
            warnings.append("frequency_max must be positive; timing quality is UNKNOWN")
    elif no_clock_enabled:
        tclk_ns = 1000.0 / NO_CLOCK_FREQUENCY_MHZ

    profile = parameters.get("qor_profile")
    if profile is None or profile == "":
        profile = "balanced"
    elif profile not in ("balanced", "timing_critical", "low_power", "area_optimized"):
        warnings.append(f"unknown qor_profile {profile!r}; using 'balanced'")
        profile = "balanced"

    budget = parameters.get("qor_power_budget_w")
    power_budget_uw = None
    if budget is not None:
        finite_budget = finite_number(budget)
        if finite_budget is not None and finite_budget > 0:
            power_budget_uw = float(finite_budget) * 1e6
        elif finite_budget != 0:
            # 0 disables the budget; anything else non-positive is invalid.
            warnings.append("qor_power_budget_w must be a positive number; power quality UNKNOWN")
    return tclk_ns, profile, power_budget_uw


def _read_raw_params_toml(workspace_root: Path) -> dict:
    path = workspace_root / "home" / "params.toml"
    if not path_is_within(path, workspace_root) or not path.is_file():
        return {}
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _detect_pdk_identity(workspace, raw_toml: Mapping) -> tuple[str | None, str | None]:
    pdk_table = raw_toml.get("pdk")
    pdk_map = pdk_table if isinstance(pdk_table, Mapping) else {}
    pdk_id = pdk_map.get("name")
    if not isinstance(pdk_id, str) or not pdk_id.strip():
        pdk_obj = getattr(workspace, "pdk", None)
        pdk_id = getattr(pdk_obj, "name", None)
    pdk_id_str = pdk_id.strip() if isinstance(pdk_id, str) and pdk_id.strip() else None

    pdk_version: str | None = None
    raw_root = pdk_map.get("root")
    if isinstance(raw_root, str) and raw_root.strip():
        pdk_version = Path(raw_root.strip()).name
    return pdk_id_str, pdk_version


def _detect_mpc66(workspace_root: Path, design: str) -> bool:
    if design.lower().startswith("mpc66"):
        return True
    project_json = workspace_root.parent / "project.json"
    if project_json.is_file():
        data = json_read(project_json)
        if isinstance(data, dict) and isinstance(data.get("mpc"), dict):
            mpc = data["mpc"]
            text = " ".join(
                str(mpc.get(k) or "")
                for k in ("contract_version", "interface_name", "display_name", "resource_id")
            ).lower()
            if "mpc66" in text or "mpc" in text:
                return True
    return False


def _read_lec_status(
    workspace_root: Path,
    directories: StepDirectories,
    flow_states: Mapping[str, str],
    design: str,
) -> tuple[str | None, str | None]:
    lec_step = SkippableStepEnum.POST_ROUTE_LEC.value
    if flow_states.get(lec_step) != StateEnum.Success.value:
        return None, None
    lec_dir = directories.path(lec_step)
    if not path_is_within(lec_dir, workspace_root) or not lec_dir.is_dir():
        return "corrupt", "post_route_lec step directory missing"

    candidates: list[Path] = [lec_dir / "result.json"]
    if design:
        candidates.append(lec_dir / "output" / f"{design}_{lec_step}_result.json")
    output_dir = lec_dir / "output"
    if path_is_within(output_dir, workspace_root) and output_dir.is_dir():
        candidates.extend(sorted(output_dir.glob("*post_route_lec*result.json")))
        candidates.extend(sorted(output_dir.glob("*result.json")))

    result_path = next(
        (
            candidate
            for candidate in dict.fromkeys(candidates)
            if path_is_within(candidate, workspace_root) and candidate.is_file()
        ),
        None,
    )
    if result_path is None:
        return "corrupt", "post_route_lec result.json missing"

    data = json_read(result_path)
    if not isinstance(data, dict):
        return "corrupt", f"unparseable post_route_lec result: {result_path.name}"

    raw_status = data.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return "corrupt", f"post_route_lec result missing status: {result_path.name}"

    normalized = raw_status.strip().lower()
    if normalized in ("not_equivalent", "failed", "falsified", "incomplete"):
        return normalized, f"post_route_lec reported status={normalized!r}"
    if normalized != "proven":
        return "corrupt", f"unknown post_route_lec status={normalized!r}"

    # When full netlist identity hashes are recorded, verify freshness if the
    # referenced netlists reside on disk under the current workspace.
    if data.get("golden_sha256") and data.get("gate_sha256"):
        from chipcompiler.tools.lec_result import lec_result_status

        checked = lec_result_status(result_path)
        if checked == "proven":
            return "proven", None
        golden_path = Path(str(data.get("golden_verilog") or ""))
        gate_path = Path(str(data.get("gate_verilog") or ""))
        if golden_path.is_file() and gate_path.is_file():
            return "stale", "post_route_lec proof is stale; golden or gate netlist changed"
    return "proven", None


def _extract_knobs_and_vt(workspace_root: Path, raw_toml: Mapping, parameters: Mapping):
    params_table = raw_toml.get("params")
    params_map = params_table if isinstance(params_table, Mapping) else {}
    config_overrides = params_map.get("config_overrides")
    cfg_map = config_overrides if isinstance(config_overrides, Mapping) else {}

    cli_overrides_path = workspace_root / "home" / "cli-param-overrides.json"
    cli_overrides = (
        json_read(cli_overrides_path)
        if path_is_within(cli_overrides_path, workspace_root) and cli_overrides_path.is_file()
        else {}
    )
    cli_map = cli_overrides if isinstance(cli_overrides, Mapping) else {}

    # hold_margin
    hold_margin = 0.10
    raw_hm = cli_map.get("timing_opt.hold_margin")
    if raw_hm is None:
        sizer_ov = cfg_map.get("sizer")
        hold_stage = sizer_ov.get("hold_stage") if isinstance(sizer_ov, Mapping) else None
        if isinstance(hold_stage, Mapping):
            raw_hm = hold_stage.get("hold_margin")
    if raw_hm is None:
        sizer_cfg = workspace_root / "config" / "sizer_ecc.json"
        if path_is_within(sizer_cfg, workspace_root) and sizer_cfg.is_file():
            data = json_read(sizer_cfg)
            hs = data.get("hold_stage") if isinstance(data, Mapping) else None
            if isinstance(hs, Mapping):
                raw_hm = hs.get("hold_margin")
    hm_num = finite_number(raw_hm)
    if hm_num is not None and hm_num >= 0:
        hold_margin = float(hm_num)

    # core_util
    core_util: float | None = None
    raw_cu = cli_map.get("floorplan.core_util")
    if raw_cu is None:
        core_table = params_map.get("core")
        if isinstance(core_table, Mapping):
            raw_cu = core_table.get("utilitization") or core_table.get("utilization")
    cu_num = finite_number(raw_cu)
    if cu_num is not None and 0 < cu_num <= 1.0:
        core_util = float(cu_num)

    # cts.max_fanout
    cts_max_fanout: int | None = None
    raw_mf = cli_map.get("cts.max_fanout")
    if raw_mf is None:
        cts_ov = cfg_map.get("cts")
        if isinstance(cts_ov, Mapping):
            raw_mf = cts_ov.get("max_fanout")
    if raw_mf is None:
        cts_cfg = workspace_root / "config" / "cts_ecc.json"
        if path_is_within(cts_cfg, workspace_root) and cts_cfg.is_file():
            data = json_read(cts_cfg)
            if isinstance(data, Mapping):
                raw_mf = data.get("max_fanout")
    mf_num = finite_number(raw_mf)
    if mf_num is not None and mf_num > 0:
        cts_max_fanout = int(round(mf_num))

    # LVT detection from sta_ecc.json liberty paths or parameters
    lvt_active = False
    sta_cfg = workspace_root / "config" / "sta_ecc.json"
    if path_is_within(sta_cfg, workspace_root) and sta_cfg.is_file():
        data = json_read(sta_cfg)
        if isinstance(data, Mapping):
            for entry in data.get("liberty") or []:
                if isinstance(entry, Mapping):
                    text = str(entry.get("file") or entry.get("path") or "").upper()
                    if "LVT" in text or "9TLVT" in text:
                        lvt_active = True
                        break
    if not lvt_active and parameters.get("lvt_active") is True:
        lvt_active = True

    return hold_margin, core_util, cts_max_fanout, lvt_active


def load_workspace_qor_inputs(workspace) -> QorInputs:
    workspace_root = Path(workspace.directory)
    design = getattr(getattr(workspace, "design", None), "name", "") or getattr(
        workspace, "name", ""
    )
    warnings: list = []
    raw_toml = _read_raw_params_toml(workspace_root)
    persisted = artifacts.workspace_params(workspace_root)
    parameters = _parameters(workspace, workspace_root)
    parameters = {**persisted, **JsonObject(parameters.get("params")), **parameters}
    if not design:
        design_table = raw_toml.get("design")
        design = (
            parameters.get("design")
            or parameters.get("Design")
            or (design_table.get("name") if isinstance(design_table, Mapping) else "")
            or ""
        )
    nested = JsonObject(parameters.get("qor"))
    for key in (
        "profile",
        "power_budget_w",
        "power_baseline_w",
        "calibration_preset",
        "agent_priors_path",
    ):
        if key in nested:
            parameters.setdefault(f"qor_{key}", nested[key])
    preset, calibration, warning = resolve_calibration(parameters.get("qor_calibration_preset"))
    if warning:
        warnings.append(warning)
    pdk_id, pdk_version = _detect_pdk_identity(workspace, raw_toml)
    priors = load_priors_overlay(
        parameters,
        workspace_root=workspace_root,
        pdk_id=pdk_id,
        pdk_version=pdk_version,
    )
    calibration = apply_priors_to_calibration(calibration, priors)
    baseline = finite_number(parameters.get("qor_power_baseline_w"))
    baseline_uw = baseline * 1e6 if baseline is not None and baseline > 0 else None
    if "qor_power_baseline_w" in parameters and baseline_uw is None:
        warnings.append("qor_power_baseline_w must be a positive number")
    tclk_ns, profile, power_budget_uw = _resolve_parameters(parameters, warnings)
    has_explicit_budget = parameters.get("qor_power_budget_w") is not None
    if has_explicit_budget and power_budget_uw is not None:
        resolved_budget_uw = power_budget_uw
        power_budget_source = "user_budget"
    elif not has_explicit_budget and baseline_uw is not None:
        resolved_budget_uw = baseline_uw
        power_budget_source = "user_baseline"
    else:
        resolved_budget_uw = None
        power_budget_source = "none"

    records = _flow_records(workspace, workspace_root)
    flow_states = _flow_states(records)
    skipped_steps = frozenset(
        raw["name"]
        for raw in records
        if raw.get("state") == StateEnum.Skipped.value or is_skipped_record(raw)
    )
    directories = StepDirectories.from_records(workspace_root, records)

    step_payloads: list = []
    analyzed_steps: list = []
    parse_failures = 0
    invalid_selector_count = 0
    placement_payload: dict | None = None
    for step_value in SCORED_STEP_VALUES:
        if flow_states.get(step_value) != StateEnum.Success.value:
            continue
        step_dir = directories.path(step_value)
        cache = step_dir / "analysis" / "qor_metrics.json"
        payload = json_read(cache) if path_is_within(cache, workspace_root) else {}
        if step_value == StepEnum.PLACEMENT.value and isinstance(payload, dict):
            placement_payload = payload
        payload_records = _payload_metrics(payload)
        if payload is None or not payload_records:
            parse_failures += 1
            continue
        payload_records = _drop_unverified_gate_metrics(step_dir, cache, payload_records, warnings)
        analyzed_steps.append(step_value)
        integrity = payload.get("integrity")
        if isinstance(integrity, dict):
            invalid_selector_count += len(integrity.get("invalid_metric_source_ids") or [])
            invalid_selector_count += len(integrity.get("invalid_detail_ids") or [])
        step_payloads.append((step_value, payload_records))

    metrics, metric_integrity_failures = _select_metrics(step_payloads, warnings)

    def _metric_value(metric_id: str) -> float | None:
        record = metrics.get(metric_id)
        return record.value if record is not None else None

    power_total_uw, power_source, power_source_kind, power_corner = _power_summary(
        workspace, directories, flow_states
    )
    corners, sta_setup_only, sta_corner_parse_failures = _corner_slack(
        workspace, directories, flow_states
    )
    egr_gcells, egr_overflowed, egr_source = _egr_overflow_grid(placement_payload)
    lec_status, lec_reason = _read_lec_status(workspace_root, directories, flow_states, design)
    hold_margin, core_util_param, cts_max_fanout, lvt_active = _extract_knobs_and_vt(
        workspace_root, raw_toml, parameters
    )
    anatomy = extract_critical_path_anatomy(workspace, directories, flow_states, tclk_ns=tclk_ns)
    trajectory = extract_stage_trajectory(workspace_root, directories, flow_states)

    return QorInputs(
        design=design,
        workspace_path=str(workspace_root),
        flow_states=flow_states,
        metrics=metrics,
        analyzed_steps=analyzed_steps,
        parse_failures=parse_failures,
        invalid_selector_count=invalid_selector_count,
        metric_integrity_failures=metric_integrity_failures,
        corners=corners,
        sta_corner_parse_failures=sta_corner_parse_failures,
        sta_expected_corners=_metric_value("sta_expected_corner_count"),
        rcx_spef_count=_metric_value("rcx_spef_file_count"),
        rcx_expected_spef=_metric_value("rcx_expected_corner_count"),
        power_total_uw=power_total_uw,
        power_source_path=str(power_source) if power_source is not None else None,
        power_source_kind=power_source_kind,
        power_corner=power_corner,
        sta_setup_only=sta_setup_only,
        tclk_ns=tclk_ns,
        profile=profile,
        power_budget_uw=resolved_budget_uw,
        power_baseline_uw=baseline_uw,
        power_budget_source=power_budget_source,
        calibration=calibration,
        calibration_preset=preset,
        core_egr=artifacts.read_core_egr_facts(
            workspace_root,
            directories,
            flow_states,
            egr_source if egr_source and Path(egr_source).suffix == ".csv" else None,
        ),
        layout_route=artifacts.read_layout_and_route_facts(
            workspace_root, directories, flow_states
        ),
        clock_skew=artifacts.read_clock_skew_facts(
            workspace_root, directories, flow_states, metrics
        ),
        emir=artifacts.read_emir_facts(workspace_root, directories, flow_states),
        priors=priors,
        skipped_steps=skipped_steps,
        lec_status=lec_status,
        lec_reason=lec_reason,
        is_mpc66=_detect_mpc66(workspace_root, design),
        current_hold_margin=hold_margin,
        current_core_util_param=core_util_param,
        current_cts_max_fanout=cts_max_fanout,
        lvt_active=lvt_active,
        critical_path_anatomy=anatomy,
        stage_trajectory=trajectory,
        config_warnings=warnings,
        egr_gcell_count=egr_gcells,
        egr_overflowed_gcell_count=egr_overflowed,
        egr_grid_source_path=egr_source,
    )
