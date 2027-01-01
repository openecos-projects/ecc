from pathlib import Path

from chipcompiler.analysis.qor.evidence import feature_data
from chipcompiler.analysis.qor.metric_registry import placeopt_metric_scope
from chipcompiler.data.artifacts.names import STA_QOR_SUMMARY_FILENAME
from chipcompiler.data.step import StepMetrics
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import WorkspaceStep
from chipcompiler.tools.ecc.qor_gates import (
    STA_DRV_METRIC_IDS,
)

STA_QOR_CORNER_FIELDS = {
    "max_WNS": "sta_worst_setup_corner",
    "max_TNS": "sta_worst_setup_tns_corner",
    "min_WNS": "sta_worst_hold_corner",
    "min_TNS": "sta_worst_hold_tns_corner",
    "Frequency [MHz]": "sta_worst_frequency_corner",
    "Reg2Reg Frequency [MHz]": "sta_worst_reg2reg_frequency_corner",
    "setup_violation_count": "sta_corner_scope",
    "hold_violation_count": "sta_corner_scope",
    "sta_corner_count": "sta_corner_scope",
    "sta_expected_corner_count": "sta_corner_scope",
    "sta_missing_corner_count": "sta_corner_scope",
    **dict.fromkeys(STA_DRV_METRIC_IDS, "sta_corner_scope"),
}


def _sta_qor_record_corner(step_metrics: StepMetrics, legacy_name: str) -> str | None:
    corner_key = STA_QOR_CORNER_FIELDS.get(legacy_name)
    if corner_key is None:
        return None

    corner = step_metrics.data.get(corner_key)
    return corner if isinstance(corner, str) and corner else None


def _sta_qor_source_file(step: WorkspaceStep) -> str | None:
    feature_dir = step.feature.dir
    if feature_dir is None or feature_dir == "":
        return None
    return str(Path(feature_dir) / "**" / STA_QOR_SUMMARY_FILENAME)


def _relative_step_path(step: WorkspaceStep, path) -> str | None:
    if path is None or path == "" or step.directory is None:
        return None
    try:
        candidate = Path(path)
        rel = candidate.relative_to(step.directory)
        if ".." in rel.parts or not candidate.resolve().is_relative_to(step.directory.resolve()):
            return None
        return rel.as_posix()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _normalise_feature_paths(step: WorkspaceStep, value):
    if isinstance(value, Path):
        return _relative_step_path(step, value) or ""
    if isinstance(value, list):
        return [_normalise_feature_paths(step, item) for item in value]
    if isinstance(value, dict):
        normalised = {}
        for key, item in value.items():
            if key in {"source_file", "feature_source", "source_files"}:
                if isinstance(item, list):
                    normalised[key] = [_relative_step_path(step, path) or "" for path in item]
                else:
                    normalised[key] = _relative_step_path(step, item) or ""
            else:
                normalised[key] = _normalise_feature_paths(step, item)
        return normalised
    return value


def _metric_scope_and_roles(step: WorkspaceStep, metric_id: str) -> tuple[str, str, str]:
    if metric_id.startswith("placeopt_"):
        scope = placeopt_metric_scope(step.name, pre_dr=metric_id.startswith("placeopt_pre_dr_"))
        return scope, "trend", "secondary"

    scope = step.name.lower().replace(" ", "_")
    project_role = "trend"
    step_role = "secondary"

    if step.name == StepEnum.SYNTHESIS.value:
        scope = "synthesis"
        step_role = "primary"
    elif step.name == StepEnum.POST_FLOORPLAN.value:
        scope = "floorplan"
        step_role = "primary"
    elif step.name == StepEnum.PLACEMENT.value:
        scope = "placement"
        step_role = "primary" if metric_id.startswith("place_") else "secondary"
    elif step.name == StepEnum.CTS.value:
        scope = "cts"
        step_role = (
            "primary"
            if metric_id.startswith("cts_") or metric_id == "clock_wirelength"
            else "secondary"
        )
    elif step.name == StepEnum.ROUTING.value:
        scope = "final_route"
        project_role = "final"
        step_role = "primary"
    elif step.name == StepEnum.DRC.value:
        scope = "final_drc"
        project_role = "gate" if metric_id == "drc_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.LVS.value:
        scope = "final_lvs"
        project_role = "gate" if metric_id == "lvs_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.ANTENNA_CHECK.value:
        scope = "final_antenna"
        project_role = "gate" if metric_id == "antenna_violation_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.RCX.value:
        scope = "signoff_rcx"
        project_role = "gate" if metric_id == "rcx_missing_corner_count" else "final"
        step_role = "primary"
    elif step.name == StepEnum.STA.value:
        scope = "all_configured_corners"
        project_role = (
            "gate"
            if metric_id
            in {
                "sta_setup_wns",
                "sta_setup_tns",
                "sta_hold_wns",
                "sta_hold_tns",
                "sta_setup_violation_count",
                "sta_hold_violation_count",
                "sta_missing_corner_count",
                *STA_DRV_METRIC_IDS,
            }
            else "final"
        )
        step_role = "primary"
    elif step.name == StepEnum.POWER_ANALYSIS.value:
        scope = "power_analysis"
        step_role = "primary"
    elif step.name == StepEnum.HARDEN.value:
        scope = "final_delivery"
        project_role = "final"
        step_role = "primary"

    return scope, project_role, step_role


def _metric_analysis_group_and_rating(
    step: WorkspaceStep, metric_id: str, project_role: str, direction: str
) -> tuple[str, dict]:
    if metric_id.startswith("placeopt_"):
        return "placeopt_optimization", {"gate": False, "score": False, "trend": True}

    rating = {
        "gate": project_role == "gate",
        "score": direction != "trend_only",
        "trend": True,
    }
    group = f"{step.name.lower()}_metrics"
    if metric_id in {"runtime_seconds", "peak_memory_mb"}:
        return "runtime", {"gate": False, "score": False, "trend": True}
    if step.name == StepEnum.RCX.value:
        if metric_id in {"rcx_output_def_exists", "rcx_output_gds_exists"}:
            return "rcx_output_artifacts", {
                "gate": False,
                "score": False,
                "trend": True,
            }
        if metric_id in {
            "rcx_spef_file_count",
            "rcx_expected_corner_count",
            "rcx_missing_corner_count",
        }:
            return "rcx_corner_coverage", {"gate": True, "score": False, "trend": True}
        if metric_id == "rcx_spef_parse_failure_count":
            return "rcx_parse_health", {"gate": True, "score": False, "trend": True}
        if metric_id.startswith("rcx_worst_"):
            return "rcx_parasitic_envelope", {
                "gate": False,
                "score": False,
                "trend": True,
            }
    if step.name == StepEnum.STA.value:
        if metric_id in {
            "sta_corner_count",
            "sta_expected_corner_count",
            "sta_missing_corner_count",
        }:
            return "sta_signoff_coverage", {"gate": True, "score": False, "trend": True}
        if metric_id in {
            "sta_setup_wns",
            "sta_setup_tns",
            "sta_setup_violation_count",
        }:
            return "sta_setup_closure", {"gate": True, "score": True, "trend": True}
        if metric_id in {
            "sta_hold_wns",
            "sta_hold_tns",
            "sta_hold_violation_count",
        }:
            return "sta_hold_closure", {"gate": True, "score": True, "trend": True}
        if metric_id in STA_DRV_METRIC_IDS:
            return "sta_drv_closure", {"gate": True, "score": False, "trend": True}
        if metric_id == "sta_frequency_mhz":
            return "sta_frequency_margin", {"gate": False, "score": True, "trend": True}
        if metric_id in {"sta_reg2reg_frequency_mhz", "sta_suggested_frequency_mhz"}:
            return "sta_frequency_margin", {"gate": False, "score": False, "trend": True}
    return group, rating


def _sta_corner_context(step: WorkspaceStep, corner: str | None) -> dict | None:
    if step.name != StepEnum.STA.value or not corner:
        return None
    feature = feature_data(step, getattr(step.feature, "step", "") or "")
    sta = feature.get("sta") if isinstance(feature, dict) else None
    signoff_metrics = sta.get("signoff_metrics") if isinstance(sta, dict) else None
    corners = signoff_metrics.get("corners") if isinstance(signoff_metrics, dict) else None
    if not isinstance(corners, list):
        return None
    for item in corners:
        if isinstance(item, dict) and item.get("sta_corner") == corner:
            return {
                key: item.get(key)
                for key in (
                    "configured_role",
                    "process_corner",
                    "voltage_v",
                    "temperature_c",
                    "rc_corner",
                    "label",
                )
            }
    return None
