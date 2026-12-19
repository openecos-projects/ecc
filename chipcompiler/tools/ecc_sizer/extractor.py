"""First-party ecc-sizer ToolDiagnosticExtractor reading per-invocation tool-result.v1.json."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.tools.protocol import ExtractionContext, Finding

RULES_FILE = Path(__file__).resolve().parent / "diagnostic-rules.v1.json"


def load_sizer_local_rules() -> dict[str, dict[str, Any]]:
    if not RULES_FILE.is_file():
        return {}
    data = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    return dict(data.get("rules", {}))


class SizerDiagnosticExtractor:
    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        _ = context
        tool_result = source.tool_result if hasattr(source, "tool_result") else source
        if not isinstance(tool_result, Mapping):
            return ()
        findings: list[Finding] = []
        for obs in tool_result.get("observations", []):
            if not isinstance(obs, Mapping):
                continue
            rule_id = str(obs.get("rule_id") or "")
            if not rule_id:
                continue
            raw_facts = obs.get("facts")
            facts_map: Mapping[str, Any] = raw_facts if isinstance(raw_facts, Mapping) else {}
            findings.append(
                Finding(
                    rule_id=rule_id,
                    rule_version=int(obs.get("rule_version") or 1),
                    summary=str(obs.get("summary") or f"Sizer reported {rule_id}"),
                    canonical_code=(
                        str(obs["canonical_code"]) if obs.get("canonical_code") else None
                    ),
                    substage=str(obs["substage"]) if obs.get("substage") else None,
                    severity=obs.get("severity", "error"),  # type: ignore[arg-type]
                    facts=facts_map,
                )
            )
        return tuple(findings)
