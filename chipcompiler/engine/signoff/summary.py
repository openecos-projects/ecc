"""Assemble report sections from a workspace or a supplied set of metrics."""

from datetime import UTC, datetime

from chipcompiler.data.types import StepEnum
from chipcompiler.engine.signoff.frequency import stage_rejected_corners
from chipcompiler.engine.signoff.inputs import (
    StepMetricStore,
    _first_str,
    _is_record,
    _query,
    collect_workspace_inputs,
)
from chipcompiler.engine.signoff.report_data import (
    PARAMETERS_STAGE,
    DesignInfo,
    DesignReportData,
    DesignReportWarning,
    EvidenceProvenanceRecord,
)
from chipcompiler.engine.signoff.report_sections import (
    _extract_congestion,
    _extract_execution,
    _extract_physical,
    _extract_power,
    _extract_routing,
    _extract_verification,
)
from chipcompiler.engine.signoff.report_text import format_text_report
from chipcompiler.engine.signoff.report_timing import (
    _extract_clock,
    _extract_corner_records,
    _extract_timing,
)


def collect_workspace_report(workspace) -> DesignReportData:
    return extract_design_report_data(collect_workspace_inputs(workspace))


def render_workspace_report(workspace) -> str:
    return format_text_report(collect_workspace_report(workspace))


def extract_design_report_data(inputs) -> DesignReportData:
    """Build a DesignReportData from collected workspace inputs.

    `inputs` carries: design_name, top_module, pdk, pdk_version,
    frequency_target, parameters, flow, step_metrics,
    step_summaries, step_hotspots, sta_timing_issues, sta_corner_reports,
    version_info (dict), generated_at, workspace_name, workspace_path.
    """
    warnings: list[DesignReportWarning] = []
    provenance: list[EvidenceProvenanceRecord] = []

    params = inputs.get("parameters") or {}
    flow = inputs.get("flow") or {}
    version_info = inputs.get("version_info") or {}

    design, run_id, timestamp = _extract_design_info(inputs, params, flow, version_info)

    store = StepMetricStore()
    store.run_id = run_id
    store.timestamp = timestamp
    raw_sources = inputs.get("step_metric_sources")
    for stage, payload in (inputs.get("step_metrics") or {}).items():
        parts = raw_sources.get(stage) if isinstance(raw_sources, dict) else None
        if isinstance(parts, list) and parts:
            for part in parts:
                store.add(stage, part)
        else:
            store.add(stage, payload)
    for source in ("step_summaries", "step_hotspots"):
        for stage, payload in (inputs.get(source) or {}).items():
            store.add(stage, payload)
    if _is_record(inputs.get("sta_timing_issues")):
        store.add(StepEnum.STA, inputs["sta_timing_issues"])
    if params:
        store.add(PARAMETERS_STAGE, params)

    def q(
        category,
        display_name,
        stage_priority,
        aliases,
        unit="",
        *,
        exclude_postsyn: bool = False,
        corner_keys=("corner",),
    ):
        return _query(
            store,
            params,
            provenance,
            category,
            display_name,
            stage_priority,
            aliases,
            unit,
            exclude_postsyn=exclude_postsyn,
            corner_keys=corner_keys,
        )

    physical = _extract_physical(q, warnings, store=store, provenance=provenance)
    sta_rejected = stage_rejected_corners(inputs, store, StepEnum.STA)
    corners = _extract_corner_records(store, inputs, rejected=sta_rejected)
    timing = _extract_timing(
        q, inputs, corners, store=store, provenance=provenance, sta_rejected=sta_rejected
    )
    clock = _extract_clock(q)
    routing = _extract_routing(q)
    congestion = _extract_congestion(q)
    power = _extract_power(q, params)
    verification = _extract_verification(q)
    execution = _extract_execution(flow)

    return DesignReportData(
        design=design,
        physical=physical,
        timing=timing,
        multi_corner_timing=corners,
        clock=clock,
        routing=routing,
        congestion=congestion,
        power=power,
        verification=verification,
        execution=execution,
        provenance=provenance,
        warnings=warnings,
    )


def _extract_design_info(inputs, params, flow, version_info):
    """Resolve DesignInfo plus the run_id/timestamp the store needs."""
    design_name = (
        _first_str(
            inputs.get("design_name"),
            inputs.get("top_module"),
            params.get("Design"),
            params.get("DESIGN"),
            params.get("DESIGN_NAME"),
            params.get("top_module"),
            params.get("TOP_MODULE"),
            flow.get("design") if _is_record(flow) else None,
            inputs.get("workspace_name"),
        )
        or "Unknown_Design"
    )
    pdk = (
        _first_str(
            inputs.get("pdk"),
            params.get("PDK"),
            params.get("pdk"),
            flow.get("pdk") if _is_record(flow) else None,
        )
        or "sky130hd"
    )
    pdk_version = _first_str(
        params.get("PDK_VERSION"),
        params.get("pdk_version"),
    )
    pdk_commit = _first_str(
        params.get("PDK_COMMIT"),
        params.get("pdk_commit"),
        params.get("PDK_GIT_COMMIT"),
        params.get("pdk_git_commit"),
        params.get("PDK_COMMIT_ID"),
        params.get("pdk_commit_id"),
        params.get("pdkCommit"),
    )
    ecc_tool = (
        _first_str(
            version_info.get("ecc_tools"),
            params.get("ECC_TOOL"),
            params.get("ecc_tool"),
            flow.get("tool") if _is_record(flow) else None,
        )
        or "ecc"
    )
    if ecc_tool == "unknown":
        ecc_tool = "ecc"
    raw_ecc_version = _first_str(
        version_info.get("ecc"),
        params.get("ECC_VERSION"),
        params.get("ecc_version"),
    )
    ecc_version = None if raw_ecc_version == "unknown" else raw_ecc_version
    ecos_studio_version = _first_str(
        version_info.get("gui"),
        params.get("ECOS_STUDIO_VERSION"),
        params.get("ecos_studio_version"),
    )
    run_id = _first_str(
        params.get("RUN_ID"),
        params.get("run_id"),
        flow.get("run_id") if _is_record(flow) else None,
    )
    timestamp = (
        _first_str(
            flow.get("timestamp") if _is_record(flow) else None,
            params.get("timestamp"),
        )
        or datetime.now(UTC).isoformat()
    )
    flow_tools = flow.get("tools") if _is_record(flow.get("tools")) else {}
    tool_versions = {k: v for k, v in flow_tools.items() if isinstance(v, str)}
    design = DesignInfo(
        design_name=design_name,
        workspace_name=inputs.get("workspace_name") or design_name,
        workspace_path=inputs.get("workspace_path") or "",
        pdk=pdk,
        pdk_version=pdk_version,
        pdk_commit=pdk_commit,
        ecc_tool=ecc_tool,
        ecc_version=ecc_version,
        ecos_studio_version=ecos_studio_version,
        tool_versions=tool_versions,
        git_commit=_first_str(params.get("GIT_COMMIT"), params.get("git_commit")),
        run_id=run_id,
        timestamp=timestamp,
        generated_at=inputs.get("generated_at") or timestamp,
    )
    return design, run_id, timestamp
