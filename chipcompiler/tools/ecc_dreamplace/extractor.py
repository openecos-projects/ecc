"""First-party ecc-dreamplace ToolDiagnosticExtractor (typed GPU/placement exceptions)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from chipcompiler.tools.protocol import ExtractionContext, Finding


class DreamPlaceDiagnosticExtractor:
    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        _ = context
        payload = source.tool_result if hasattr(source, "tool_result") else source
        if not isinstance(payload, Mapping):
            return ()
        exc_type = str(payload.get("exception_type") or "")
        message = str(payload.get("message") or "DreamPlace execution error")
        phase = str(payload.get("phase") or "placement")
        if exc_type == "GpuInitFailure":
            return (
                Finding(
                    rule_id="dreamplace.gpu_init_failure",
                    rule_version=1,
                    summary=message,
                    canonical_code="tool.gpu_runtime_failed",
                    substage=phase,
                    severity="error",
                    facts={
                        "phase": phase,
                        "solver_started": bool(payload.get("solver_started", False)),
                    },
                ),
            )
        if exc_type == "PlacementInfeasible":
            return (
                Finding(
                    rule_id="dreamplace.placement_infeasible",
                    rule_version=1,
                    summary=message,
                    canonical_code="placement.area_or_density_infeasible",
                    substage=phase,
                    severity="blocker",
                ),
            )
        if exc_type == "NumericalDivergence":
            return (
                Finding(
                    rule_id="dreamplace.numerical_divergence",
                    rule_version=1,
                    summary=message,
                    canonical_code="placement.numerical_divergence",
                    substage=phase,
                    severity="blocker",
                ),
            )
        return ()
