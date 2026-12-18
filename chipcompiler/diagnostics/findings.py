"""Build report checks and their corresponding canonical v2 diagnostic records together."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, TypedDict

from .model import (
    DiagnosticRecord,
    RemediationAction,
    build_diagnostic_record,
)

Severity = Literal["blocker", "error", "warning", "info", "notice"]
Scope = Literal[
    "workspace", "project", "flow", "step", "invocation", "tool", "artifact", "environment"
]


def finding(
    code: str,
    summary: str,
    *,
    severity: Severity = "blocker",
    step: str = "",
    scope: Scope = "workspace",
    facts: dict | None = None,
    actions: list[RemediationAction] | None = None,
    tool: str = "ecc",
    adapter: str = "ecc_core",
    confidence: Literal["confirmed", "likely", "unknown"] = "confirmed",
    origin: Literal["native", "runtime_fact", "unknown"] = "native",
    attempt_id: str | None = None,
    termination_refs: list[str] | None = None,
) -> DiagnosticRecord:
    return build_diagnostic_record(
        code=code,
        summary=summary,
        scope=scope,
        severity=severity,
        confidence=confidence,
        origin=origin,
        adapter=adapter,
        tool=tool,
        correlation={"step_id": step or None, "attempt_id": attempt_id},
        termination_refs=termination_refs,
        cause_step=step or None,
        recovery_start_step=step or None,
        facts=facts,
        actions=actions,
    )


class Check(TypedDict):
    id: str
    category: str
    status: str
    step: str
    summary: str


@dataclass
class Checks:
    items: list[Check] = field(default_factory=list)
    diagnostics: list[DiagnosticRecord] = field(default_factory=list)

    def add(self, category: str, code: str, status: str, summary: str, step: str = "") -> None:
        self.items.append(
            Check(id=code, category=category, status=status, summary=summary, step=step)
        )

    def report(self, category: str, record: DiagnosticRecord) -> None:
        self.diagnostics.append(record)
        self.add(
            category,
            record["code"],
            record["severity"],
            record["summary"],
            str(record.get("cause_step") or ""),
        )
