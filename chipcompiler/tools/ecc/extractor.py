"""First-party ecc-tools ToolDiagnosticExtractor (consumes tool-result.v1.json & NativeToolError)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from chipcompiler.tools.protocol import ExtractionContext, Finding


class EccDiagnosticExtractor:
    def extract(
        self,
        source: Any,
        context: ExtractionContext,
    ) -> tuple[Finding, ...]:
        _ = context
        tool_result = source.tool_result if hasattr(source, "tool_result") else source
        if not isinstance(tool_result, Mapping):
            return ()
        observations = tool_result.get("observations")
        if not isinstance(observations, list):
            return ()
        findings: list[Finding] = []
        for obs in observations:
            if not isinstance(obs, Mapping):
                continue
            rule_id = str(obs.get("rule_id") or "ecc.observation")
            findings.append(
                Finding(
                    rule_id=rule_id,
                    rule_version=int(obs.get("rule_version") or 1),
                    summary=str(obs.get("summary") or rule_id),
                    canonical_code=str(obs["canonical_code"]) if obs.get("canonical_code") else None,
                    substage=str(obs["substage"]) if obs.get("substage") else None,
                    severity=obs.get("severity", "error"),  # type: ignore[arg-type]
                    facts=obs.get("facts") if isinstance(obs.get("facts"), Mapping) else {},
                )
            )
        return tuple(findings)
