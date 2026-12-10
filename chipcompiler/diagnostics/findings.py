"""Build report checks and their corresponding diagnostic records together."""

from dataclasses import dataclass, field
from typing import Literal, TypedDict

from .model import DiagnosticRecord, RemediationAction, diagnostic_fingerprint

Severity = Literal["blocker", "warning", "notice"]
Scope = Literal["workspace", "project", "step", "environment"]


def finding(
    code: str,
    summary: str,
    *,
    severity: Severity = "blocker",
    step: str = "",
    scope: Scope = "workspace",
    facts: dict | None = None,
    actions: list[RemediationAction] | None = None,
) -> DiagnosticRecord:
    identity = diagnostic_fingerprint(scope, code, step, facts or {}, summary)
    record: DiagnosticRecord = {
        "schema_version": 1,
        "id": identity,
        "fingerprint": identity,
        "scope": scope,
        "severity": severity,
        "confidence": "confirmed",
        "kind": code.partition(".")[0],
        "code": code,
        "summary": summary,
    }
    if step:
        record.update(cause_step=step, recovery_start_step=step)
    if facts:
        record["facts"] = facts
    if actions:
        record["actions"] = actions
    return record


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
            record.get("cause_step", ""),
        )
