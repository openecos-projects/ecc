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

KNOWN_DATA_TYPES = frozenset(
    {
        "runtime",
        "metric",
        "log_excerpt",
        "source_rtl",
        "constraints",
        "layout",
        "environment",
        "crash_raw",
        "repro",
        "credential",
    }
)

EXPORT_SAFE_FORBIDDEN_DATA_TYPES = frozenset(
    {
        "log_excerpt",
        "source_rtl",
        "constraints",
        "layout",
        "environment",
        "crash_raw",
        "repro",
        "credential",
    }
)

_SECRET_PATTERNS = (
    re.compile(r"\b(?:ecc|ecos)_(?:pat|tok|sk|pk)_[A-Za-z0-9_-]{8,}\b", re.I),
    re.compile(r"\b(?:sk|pk|tok|pat|ghp|gho|ghu|ghs|glpat|ecos|ecc)_[A-Za-z0-9_-]{8,}\b", re.I),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|glpat-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b", re.I),
    re.compile(
        r"\b(?:api[_-]?key|secret|token|password|passwd|authorization|cookie)\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?",
        re.I,
    ),
)
_IDENTITY_PATTERNS = (
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
)
_PATH_PATTERNS = (
    re.compile(r"(?:/[A-Za-z0-9._-]+){2,}"),
    re.compile(r"[A-Za-z]:\\(?:[^\\\s\"']+\\)*[^\\\s\"']+"),
)
_MEM_ADDR_PATTERN = re.compile(r"\b0x[0-9a-fA-F]{6,16}\b")


def contains_secret_or_sentinel(text: str) -> bool:
    """Return True if text matches any credential/secret pattern (FI-72)."""
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def safe_redact_text(
    text: str,
    *,
    strip_paths: bool = False,
    strip_memory_addresses: bool = False,
    strip_identities: bool = False,
    custom_redactor: Callable[[str], str] | None = None,
) -> str | None:
    """Fail-closed text redactor. Returns None if redaction raises."""
    try:
        out = custom_redactor(text) if custom_redactor else text
        for pattern in _SECRET_PATTERNS:
            out = pattern.sub("[REDACTED_SECRET]", out)
        if strip_identities:
            for pattern in _IDENTITY_PATTERNS:
                out = pattern.sub("<redacted_id>", out)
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
                strip_identities=export_safe,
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
    """Project a DiagnosticRecord v2 for the specified audience exit (strict whitelist, P0-N01)."""
    if audience not in AUDIENCE_PURPOSE:
        audience = "support_export"
    export_safe = audience == "support_export"
    purpose = AUDIENCE_PURPOSE[audience]
    tags = record.get("privacy_tags") if isinstance(record.get("privacy_tags"), Mapping) else {}
    sensitivity = str(tags.get("sensitivity") or "confidential")
    data_types = [str(dt) for dt in (tags.get("data_types") or ["runtime"])]
    allowed_purposes = set(str(p) for p in (tags.get("allowed_purposes") or []))
    handling = set(str(h) for h in (tags.get("handling") or []))

    producer = record.get("producer") if isinstance(record.get("producer"), Mapping) else {}
    is_tool_crash = record.get("category") == "tool_crash"
    is_experimental = producer.get("rule_maturity") == "experimental"

    sensitivity_level = SENSITIVITY_LEVEL.get(sensitivity, 3)  # Unknown fails closed as secret
    has_unknown_data_type = any(dt not in KNOWN_DATA_TYPES for dt in data_types)
    has_credential = "credential" in data_types or sensitivity_level >= 3
    handling_omit = bool(handling & {"omit", "encrypt_isolated"})
    purpose_allowed = purpose in allowed_purposes
    sensitivity_allowed = sensitivity_level <= MAX_SENSITIVITY_BY_AUDIENCE[audience]
    export_safe_blocked = export_safe and (
        has_unknown_data_type or bool(set(data_types) & EXPORT_SAFE_FORBIDDEN_DATA_TYPES)
    )

    # P0-N01: ALL 4D dimensions (sensitivity, data_types, allowed_purposes, handling) MUST pass;
    # NEVER bypass sensitivity checks for ExportSafe.
    must_omit = (
        has_credential
        or handling_omit
        or has_unknown_data_type
        or (not purpose_allowed and audience not in {"cli_user", "studio_user"})
        or (not sensitivity_allowed)
        or export_safe_blocked
    )

    strip_paths = export_safe or audience == "ai_context"
    code = str(record.get("code") or "tool.unclassified_failure")
    raw_summary = str(record.get("summary") or "")
    if must_omit:
        summary = f"[Redacted summary for {code}]"
    else:
        summary = (
            safe_redact_text(
                raw_summary,
                strip_paths=strip_paths,
                strip_memory_addresses=export_safe,
                strip_identities=export_safe,
                custom_redactor=custom_redactor,
            )
            or f"[Redacted summary for {code}]"
        )

    raw_corr = record.get("correlation") if isinstance(record.get("correlation"), Mapping) else {}
    if export_safe:
        correlation: dict[str, Any] = {
            "trace_id": safe_redact_text(
                str(raw_corr["trace_id"]),
                strip_paths=True,
                strip_memory_addresses=True,
                strip_identities=True,
                custom_redactor=custom_redactor,
            )
            if isinstance(raw_corr.get("trace_id"), str)
            else None,
            "step_id": safe_redact_text(
                str(raw_corr["step_id"]),
                strip_paths=True,
                strip_memory_addresses=True,
                strip_identities=True,
                custom_redactor=custom_redactor,
            )
            if isinstance(raw_corr.get("step_id"), str)
            else None,
        }
    else:
        correlation = {
            k: raw_corr[k]
            for k in (
                "trace_id",
                "project_id",
                "workspace_id",
                "workspace_revision",
                "job_id",
                "job_attempt",
                "run_id",
                "step_id",
                "attempt_id",
                "invocation_id",
            )
            if k in raw_corr
        }

    raw_evidence = record.get("evidence") if isinstance(record.get("evidence"), list) else []
    evidence: list[dict[str, Any]] = []
    if not must_omit:
        for item in raw_evidence:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if export_safe:
                if item_type in {"metric", "checklist"}:
                    def _safe_ev_val(v: Any) -> Any:
                        if isinstance(v, str):
                            return safe_redact_text(
                                v,
                                strip_paths=True,
                                strip_memory_addresses=True,
                                strip_identities=True,
                                custom_redactor=custom_redactor,
                            )
                        return v

                    evidence.append(
                        {
                            "type": item_type,
                            "artifact_ref": "<redacted_ref>",
                            "section": _safe_ev_val(item.get("section")),
                            "metric_key": _safe_ev_val(item.get("metric_key")),
                            "observed": _safe_ev_val(item.get("observed")),
                            "limit": _safe_ev_val(item.get("limit")),
                            "unit": _safe_ev_val(item.get("unit")),
                        }
                    )
            else:
                copied = dict(item)
                ev_strip_paths = audience in {"ai_context", "web_user"}
                for text_field in ("text", "excerpt"):
                    if isinstance(copied.get(text_field), str):
                        redacted = safe_redact_text(
                            copied[text_field],
                            strip_paths=ev_strip_paths,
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

    # P0-N01: Build strictly from empty whitelist dict — NEVER preserve unknown extra keys!
    raw_outcome = record.get("outcome") if isinstance(record.get("outcome"), Mapping) else {}
    raw_relations = record.get("relations") if isinstance(record.get("relations"), list) else []
    raw_terms = (
        record.get("termination_refs") if isinstance(record.get("termination_refs"), list) else []
    )
    projected: dict[str, Any] = {
        "schema_version": record.get("schema_version", 2),
        "occurrence_id": record.get("occurrence_id"),
        # Fingerprint is NEVER recomputed after projection/redaction!
        "fingerprint": record.get("fingerprint"),
        "scope": record.get("scope"),
        "category": record.get("category"),
        "code": code,
        "severity": record.get("severity"),
        "confidence": record.get("confidence"),
        "origin": record.get("origin"),
        "producer": {
            "component": producer.get("component"),
            "adapter": producer.get("adapter"),
            "tool": producer.get("tool"),
            "tool_version": producer.get("tool_version"),
            "rule_id": producer.get("rule_id"),
            "rule_version": producer.get("rule_version"),
            "rule_maturity": producer.get("rule_maturity"),
        },
        "correlation": correlation,
        "outcome": {
            "execution": raw_outcome.get("execution"),
            "domain": raw_outcome.get("domain"),
            "gate": raw_outcome.get("gate"),
            "integrity": raw_outcome.get("integrity"),
        },
        "termination_refs": [] if export_safe else list(raw_terms),
        "relations": [
            {
                "type": r.get("type"),
                "target_occurrence_id": r.get("target_occurrence_id"),
            }
            for r in raw_relations
            if isinstance(r, Mapping)
        ],
        "summary": summary,
        "facts": (
            {}
            if must_omit
            else _sanitize_facts(
                record.get("facts") if isinstance(record.get("facts"), Mapping) else {},
                audience,
                custom_redactor,
            )
        ),
        "evidence": evidence,
        "actions": actions,
        "repro_ref": repro_ref,
        "privacy_tags": {
            "sensitivity": sensitivity,
            "data_types": data_types,
            "allowed_purposes": list(tags.get("allowed_purposes") or []),
            "handling": list(tags.get("handling") or []),
        },
    }
    for opt_key in ("cause_step", "substage", "recovery_start_step", "message_key"):
        if opt_key in record:
            projected[opt_key] = record.get(opt_key)
    for opt_list_key in ("blocked_steps", "affected_steps"):
        if isinstance(record.get(opt_list_key), list):
            projected[opt_list_key] = list(record[opt_list_key])
    return projected


def project_ecos_error_for_audience(
    error: Mapping[str, Any],
    audience: str,
    *,
    custom_redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Project an EcosError operational envelope for an audience (strict whitelist)."""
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
            strip_identities=export_safe,
            custom_redactor=custom_redactor,
        )
        or f"Operation failed ({code})"
    )
    projected: dict[str, Any] = {
        "schema_version": error.get("schema_version", 1),
        "occurrence_id": error.get("occurrence_id"),
        "code": code,
        "category": error.get("category"),
        "retryable": bool(error.get("retryable", False)),
        "retry_mode": error.get("retry_mode", "never"),
        "message": safe_msg,
    }
    for key in ("request_id", "trace_id", "message_key"):
        if key in error and error[key] is not None:
            projected[key] = error[key]
    if isinstance(error.get("field_errors"), list):
        projected["field_errors"] = [
            {
                "path": str(fe.get("path") or ""),
                "code": str(fe.get("code") or ""),
                "message": safe_redact_text(
                    str(fe.get("message") or ""),
                    strip_paths=strip_paths,
                    strip_memory_addresses=export_safe,
                    strip_identities=export_safe,
                    custom_redactor=custom_redactor,
                )
                or "Invalid field",
            }
            for fe in error["field_errors"]
            if isinstance(fe, Mapping)
        ]
    if isinstance(error.get("details"), Mapping):
        projected["details"] = _sanitize_facts(error["details"], audience, custom_redactor)
    if isinstance(error.get("diagnostic"), Mapping):
        raw_diag = error["diagnostic"]
        raw_oc = raw_diag.get("outcome") if isinstance(raw_diag.get("outcome"), Mapping) else {}
        diag: dict[str, Any] = {
            "occurrence_id": raw_diag.get("occurrence_id"),
            "fingerprint": raw_diag.get("fingerprint"),
            "code": raw_diag.get("code"),
            "category": raw_diag.get("category"),
            "severity": raw_diag.get("severity"),
            "confidence": raw_diag.get("confidence"),
            "origin": raw_diag.get("origin"),
            "summary": (
                safe_redact_text(
                    str(raw_diag.get("summary") or ""),
                    strip_paths=strip_paths,
                    strip_memory_addresses=export_safe,
                    strip_identities=export_safe,
                    custom_redactor=custom_redactor,
                )
                or f"Diagnostic {raw_diag.get('code', code)}"
            ),
            "outcome": {
                "execution": raw_oc.get("execution"),
                "domain": raw_oc.get("domain"),
                "gate": raw_oc.get("gate"),
                "integrity": raw_oc.get("integrity"),
            },
        }
        for opt_key in ("step_id", "tool", "rule_id", "rule_maturity"):
            if opt_key in raw_diag:
                diag[opt_key] = raw_diag[opt_key]
        projected["diagnostic"] = diag
    return projected
