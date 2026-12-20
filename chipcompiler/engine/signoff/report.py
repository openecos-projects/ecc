"""Design-summary report extraction for an ECC workspace.

Python port of the ECOS Studio GUI extractor
(ecos/gui/packages/shared/src/utils/designReportExtract.ts), essence rather
than line-by-line: the data contract, the alias-based multi-stage metric
lookup, the derived-value rules, and the workspace file walk. Deliberately
trimmed relative to the GUI: no resource-index API branches, no hardcoded
corner candidates (STA corners come from the configured signoff matrix via
tools.ecc.sta_qor), no LaTeX/Markdown/CSV/Typst formatting concerns, and no
DRC statis-CSV parsing (the DRC stage metrics already carry the counts).
"""

# Data contract, parsers, and lookup helpers live in sibling modules to keep
# each under the repo's file-size bar; re-exported here as the public surface.
from chipcompiler.engine.signoff.report_data import (  # noqa: F401
    PARAMETERS_STAGE,
    ClockMetrics,
    CongestionMetrics,
    CornerTimingRecord,
    DesignInfo,
    DesignReportData,
    DesignReportWarning,
    EvidenceProvenanceRecord,
    ExecutionMetrics,
    PhysicalMetrics,
    PowerMetrics,
    RoutingMetrics,
    StageExecutionRecord,
    TimingMetrics,
    VerificationMetrics,
)
from chipcompiler.engine.signoff.report_extract import (  # noqa: F401
    StepMetricStore,
    _find_metric_in_record,
    _first_str,
    _get_nested_value,
    _is_record,
    _parse_corner_attributes,
    _parse_number,
    _query,
    format_duration,
    parse_power_rpt,
    parse_qor_summary_rpt,
    parse_runtime_seconds,
)
from chipcompiler.engine.signoff.report_sections import (  # noqa: F401
    _AREA_STAGES,
    _extract_congestion,
    _extract_execution,
    _extract_physical,
    _extract_power,
    _extract_routing,
    _extract_verification,
)
from chipcompiler.engine.signoff.report_timing import (  # noqa: F401
    _extract_clock,
    _extract_corner_records,
    _extract_timing,
)
from chipcompiler.engine.signoff.summary import (
    collect_workspace_report as collect_workspace_report,
)
from chipcompiler.engine.signoff.summary import (
    extract_design_report_data as extract_design_report_data,
)
from chipcompiler.engine.signoff.summary import (
    render_workspace_report,
)


def generate_text_report(workspace, *, refresh_analysis: bool = False) -> str:
    """Render the text design summary for a workspace.

    Default is extract-as-is: the engine refreshes each step's analysis
    after it succeeds, and inspect/export already refresh on their path.
    """
    if refresh_analysis:
        from chipcompiler.engine.flow.runner import EngineFlow
        from chipcompiler.engine.signoff.models import SignoffPackageOptions

        EngineFlow(workspace).collect_signoff_package(
            SignoffPackageOptions(archive=False, materialize=False, refresh_analysis=True)
        )
    return render_workspace_report(workspace)
