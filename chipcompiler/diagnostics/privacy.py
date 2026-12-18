"""4D Privacy Projection (`project_for_audience`) across all ECOS exits.

Matches `@ecos/error-core/src/privacy.ts`:
- Never recomputes `fingerprint` after redaction.
- Unknown privacy tags / secret sensitivity fail closed.
- Redactor exceptions omit fields rather than falling back to raw content.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

AUDIENCE_PURPOSE: dict[str, str] = {
    "cli_user": "local_diagnostics",
    "web_user": "local_diagnostics",
    "studio_user": "local_diagnostics",
    "admin_ops": "platform_ops",
    "support_export": "support_export",
    "ops_restricted": "ops_restricted",
    "ai_context": "ai_context",
    "benchmark": "platform_ops",
}

MAX_SENSITIVITY_BY_AUDIENCE: dict[str, int] = {
    "cli_user": 2,
    "web_user": 1,
    "studio_user": 2,
    "admin_ops": 2,
    "support_export": 0,
    "ops_restricted": 2,
    "ai_context": 1,
    "benchmark": 1,
}

SENSITIVITY_LEVEL: dict[str, int] = {
    "public": 0,
    "project": 1,
    "confidential": 2,
    "secret": 3,
}

EXPORT_SAFE_FORBIDDEN_DATA_TYPES = frozenset(
    {"source_rtl", "constraints", "layout", "environment", "crash_raw", "repro", "credential"}
)

_SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|pk|tok|pat|ghp|glpat|ecos)_[A-Za-z0-9_-]{8,}\b", re.I),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b", re.I),
    re.compile(
        r"\b(?:api[_-]?key|secret|token|password|passwd|authorization)\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?",
        re.I,
    ),
)
_PATH_PATTERNS = (
    re.compile(r"(?:/[A-Za-z0-9._-]+){2,}"),
    re.compile(r"[A-Za-z]:\\(?:[^\\\s\"']+\\)*[^\\\s\"']+"),
)
_MEM_ADDR_PATTERN = re.compile(r"\b0x[0-9a-fA-F]{6,16}\b")


def safe_redact_text(
    text: str,
    *,
    strip_paths: bool = False,
    strip_memory_addresses: bool = False,
    custom_redactor: Callable[[str], str] | None = None,
) -> str | None:
    """Fail-closed text redactor. Returns None if redaction raises."""
    try:
        out = custom_redactor(text) if custom_redactor else text
        for pattern in _SECRET_PATTERNS:
            out = pattern.sub("[REDACTED_SECRET]", out)
        if strip_paths:
            for pattern in _PATH_PATTERNS:
                out = pattern.sub("<redacted_path>", out)
        if strip_memory_addresses:
            out = _MEM_ADDR_PATTERN.sub("<redacted_addr>", out)
        return out
    except Exception:
        return None


def _sanitize_facts(
    facts: Mapping[str, Any],
    audience: str,
    custom_redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    export_safe = audience == "support_export"
    strip_paths = export_safe or audience == "ai_context"
    clean: dict[str, Any] = {}
    for key, val in facts.items():
        lk = key.lower()
        if any(s in lk for s in ("token", "secret", "password")) or (
            "key" in lk and "metric_key" not in lk and "message_key" not in lk
        ):
            continue
        if strip_paths and any(s in lk for s in ("path", "host", "addr")):
            continue
        if isinstance(val, str):
            redacted = safe_redact_text(
                val,
                strip_paths=strip_paths,
                strip_memory_addresses=export_safe,
                custom_redactor=custom_redactor,
            )
            if redacted is not None:
                clean[key] = redacted
        elif isinstance(val, (int, float, bool)) or val is None:
            clean[key] = val
    return clean


def project_diagnostic_for_audience(
    record: Mapping[str, Any],
    audience: str,
    *,
    custom_redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Project a DiagnosticRecord v2 for the specified audience exit."""
    if audience not in AUDIENCE_PURPOSE:
        audience = "support_export"
    export_safe = audience == "support_export"
    purpose = AUDIENCE_PURPOSE[audience]
    tags = record.get("privacy_tags") if isinstance(record.get("privacy_tags"), Mapping) else {}
    sensitivity = str(tags.get("sensitivity") or "confidential")
    data_types = list(tags.get("data_types") or ["runtime"])
    allowed_purposes = set(tags.get("allowed_purposes") or [])
    handling = set(tags.get("handling") or [])

    producer = record.get("producer") if isinstance(record.get("producer"), Mapping) else {}
    is_tool_crash = record.get("category") == "tool_crash"
    is_experimental = producer.get("rule_maturity") == "experimental"

    has_credential = "credential" in data_types or sensitivity == "secret"
    handling_omit = bool(handling & {"omit", "encrypt_isolated"})
    purpose_allowed = purpose in allowed_purposes
    sensitivity_allowed = (
        SENSITIVITY_LEVEL.get(sensitivity, 3) <= MAX_SENSITIVITY_BY_AUDIENCE[audience]
    )
    export_safe_blocked = export_safe and bool(set(data_types) & EXPORT_SAFE_FORBIDDEN_DATA_TYPES)

    must_omit = (
        has_credential
        or handling_omit
        or (not purpose_allowed and audience not in {"cli_user", "studio_user"})
        or (not sensitivity_allowed and not export_safe)
        or export_safe_blocked
    )

    code = str(record.get("code") or "tool.unclassified_failure")
    raw_summary = str(record.get("summary") or "")
    if must_omit:
        summary = f"[Redacted summary for {code}]"
    else:
        summary = (
            safe_redact_text(
                raw_summary,
                strip_paths=export_safe or audience == "ai_context",
                strip_memory_addresses=export_safe,
                custom_redactor=custom_redactor,
            )
            or f"[Redacted summary for {code}]"
        )

    raw_corr = record.get("correlation") if isinstance(record.get("correlation"), Mapping) else {}
    correlation = (
        {"trace_id": raw_corr.get("trace_id"), "step_id": raw_corr.get("step_id")}
        if export_safe
        else dict(raw_corr)
    )

    raw_evidence = record.get("evidence") if isinstance(record.get("evidence"), list) else []
    evidence: list[dict[str, Any]] = []
    if not must_omit:
        for item in raw_evidence:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if export_safe:
                if item_type in {"metric", "checklist"}:
                    evidence.append(
                        {
                            "type": item_type,
                            "artifact_ref": "<redacted_ref>",
                            "section": item.get("section"),
                            "metric_key": item.get("metric_key"),
                            "observed": item.get("observed"),
                            "limit": item.get("limit"),
                            "unit": item.get("unit"),
                        }
                    )
            else:
                copied = dict(item)
                strip_paths = audience in {"ai_context", "web_user"}
                for text_field in ("text", "excerpt"):
                    if isinstance(copied.get(text_field), str):
                        redacted = safe_redact_text(
                            copied[text_field],
                            strip_paths=strip_paths,
                            custom_redactor=custom_redactor,
                        )
                        if redacted is None:
                            copied.pop(text_field, None)
                        else:
                            copied[text_field] = redacted
                evidence.append(copied)

    raw_actions = record.get("actions") if isinstance(record.get("actions"), list) else []
    actions: list[dict[str, Any]] = []
    if audience not in {"support_export", "benchmark"}:
        for action in raw_actions:
            if not isinstance(action, Mapping):
                continue
            if action.get("tier") == "auto" and (is_tool_crash or is_experimental):
                continue
            actions.append(dict(action))

    repro_ref = (
        record.get("repro_ref")
        if audience in {"cli_user", "studio_user", "ops_restricted"}
        else None
    )

    projected = dict(record)
    # Fingerprint is NEVER recomputed after projection/redaction!
    projected["fingerprint"] = record.get("fingerprint")
    projected["correlation"] = correlation
    projected["summary"] = summary
    projected["facts"] = (
        {}
        if must_omit
        else _sanitize_facts(
            record.get("facts") if isinstance(record.get("facts"), Mapping) else {},
            audience,
            custom_redactor,
        )
    )
    projected["evidence"] = evidence
    projected["actions"] = actions
    projected["repro_ref"] = repro_ref
    return projected


def project_ecos_error_for_audience(
    error: Mapping[str, Any],
    audience: str,
    *,
    custom_redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Project an EcosError operational envelope for an audience."""
    if audience not in AUDIENCE_PURPOSE:
        audience = "support_export"
    export_safe = audience == "support_export"
    strip_paths = audience not in {"cli_user", "studio_user"}
    code = str(error.get("code") or "engine.unhandled_exception")
    safe_msg = (
        safe_redact_text(
            str(error.get("message") or ""),
            strip_paths=strip_paths,
            strip_memory_addresses=export_safe,
            custom_redactor=custom_redactor,
        )
        or f"Operation failed ({code})"
    )
    projected = dict(error)
    projected["message"] = safe_msg
    if isinstance(error.get("details"), Mapping):
        projected["details"] = _sanitize_facts(error["details"], audience, custom_redactor)
    if isinstance(error.get("diagnostic"), Mapping):
        diag = dict(error["diagnostic"])
        diag["fingerprint"] = error["diagnostic"].get("fingerprint")
        diag["summary"] = (
            safe_redact_text(
                str(diag.get("summary") or ""),
                strip_paths=strip_paths,
                strip_memory_addresses=export_safe,
                custom_redactor=custom_redactor,
            )
            or f"Diagnostic {diag.get('code', code)}"
        )
        projected["diagnostic"] = diag
    return projected
