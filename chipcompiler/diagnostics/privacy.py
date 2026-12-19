"""4D Privacy Projection (`project_for_audience`) across all ECOS exits.

Matches `@ecos/error-core/src/privacy.ts`:
- Never recomputes `fingerprint` after redaction.
- Unknown privacy tags / secret sensitivity fail closed.
- Redactor exceptions omit fields rather than falling back to raw content.
"""

from __future__ import annotations

import json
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
    # P0-N01: No leading \b on distinctive token prefixes so adjacent text like `v1ecc_pat_...` is
    # ALWAYS caught!
    re.compile(r"(?:ecc|ecos)_(?:pat|tok|sk|pk)_[A-Za-z0-9_-]{8,}", re.I),
    re.compile(r"(?:ghp|gho|ghu|ghs|glpat)_[A-Za-z0-9_-]{8,}", re.I),
    re.compile(r"\b(?:sk|pk|tok|pat|ecos|ecc)_[A-Za-z0-9_-]{8,}", re.I),
    re.compile(
        r"(?:sk-[A-Za-z0-9_-]{12,}|glpat-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})"
    ),
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*"
        r"(?:PRIVATE KEY|OPENSSH PRIVATE KEY|RSA PRIVATE KEY|EC PRIVATE KEY)-----"
        r"[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
        re.I,
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I),
    re.compile(
        r"\b(?:api[_-]?key|secret|token|password|passwd|authorization|cookie)\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?",
        re.I,
    ),
)
_INDEPENDENT_SECRET_SENTINEL = re.compile(
    r"(?:ecc|ecos)_(?:pat|tok|sk|pk)_|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|glpat-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}",
    re.I,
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
    """Return True if text matches any credential/secret pattern or independent sentinel (FI-72 /
    P0-N01).
    """
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS) or bool(
        _INDEPENDENT_SECRET_SENTINEL.search(text)
    )


def safe_redact_text(
    text: str,
    *,
    strip_paths: bool = False,
    strip_memory_addresses: bool = False,
    strip_identities: bool = False,
    custom_redactor: Callable[[str], str] | None = None,
) -> str | None:
    """Fail-closed text redactor. Returns None if redaction raises or secret remains."""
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
        if contains_secret_or_sentinel(out):
            return None
        return out
    except Exception:
        return None


_V2_FINGERPRINT_RE = re.compile(r"^v2:[0-9a-f]{32}$")
_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _scrub_leaked_secrets_in_tree(value: Any, key_name: str | None = None) -> Any:
    if isinstance(value, str):
        if key_name == "fingerprint" and _V2_FINGERPRINT_RE.match(value):
            return value
        if contains_secret_or_sentinel(value):
            cleaned = safe_redact_text(
                value,
                strip_paths=True,
                strip_memory_addresses=True,
                strip_identities=True,
            )
            return (
                cleaned
                if cleaned is not None and not contains_secret_or_sentinel(cleaned)
                else "[REDACTED_SECRET]"
            )
        return value
    if isinstance(value, list):
        return [_scrub_leaked_secrets_in_tree(item) for item in value]
    if isinstance(value, Mapping):
        return {k: _scrub_leaked_secrets_in_tree(v, str(k)) for k, v in value.items()}
    return value


def _assert_no_leaked_secrets(projected: dict[str, Any]) -> dict[str, Any]:
    scrubbed = _scrub_leaked_secrets_in_tree(projected)
    serialized = json.dumps(scrubbed, ensure_ascii=False, sort_keys=True)
    if contains_secret_or_sentinel(serialized):
        raise ValueError("Privacy projection fail-closed: secret pattern remained after projection")
    return scrubbed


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
    raw_tags = record.get("privacy_tags")
    tags: Mapping[str, Any] = raw_tags if isinstance(raw_tags, Mapping) else {}
    sensitivity = str(tags.get("sensitivity") or "confidential")
    data_types = [str(dt) for dt in (tags.get("data_types") or ["runtime"])]
    allowed_purposes = {str(p) for p in (tags.get("allowed_purposes") or [])}
    handling = {str(h) for h in (tags.get("handling") or [])}

    raw_producer = record.get("producer")
    producer: Mapping[str, Any] = raw_producer if isinstance(raw_producer, Mapping) else {}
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

    def _redact_meta_required(
        val: Any, fallback: str, max_len: int, *, omit_when_sensitive: bool = False
    ) -> str:
        if omit_when_sensitive and must_omit:
            return fallback[:max_len]
        if not isinstance(val, str) or not val:
            return fallback[:max_len]
        cleaned = safe_redact_text(
            val,
            strip_paths=strip_paths,
            strip_memory_addresses=export_safe,
            strip_identities=export_safe,
            custom_redactor=custom_redactor,
        )
        if not cleaned:
            return fallback[:max_len]
        return cleaned[:max_len]

    def _redact_meta_optional(
        val: Any, max_len: int, *, omit_when_sensitive: bool = False
    ) -> str | None:
        if val is None:
            return None
        if omit_when_sensitive and must_omit:
            return None
        if not isinstance(val, str):
            return None
        cleaned = safe_redact_text(
            val,
            strip_paths=strip_paths,
            strip_memory_addresses=export_safe,
            strip_identities=export_safe,
            custom_redactor=custom_redactor,
        )
        if cleaned is None:
            return None
        return cleaned[:max_len]

    raw_corr_obj = record.get("correlation")
    raw_corr: Mapping[str, Any] = raw_corr_obj if isinstance(raw_corr_obj, Mapping) else {}
    if export_safe:
        raw_trace = raw_corr.get("trace_id")
        correlation: dict[str, Any] = {
            "trace_id": raw_trace
            if isinstance(raw_trace, str) and _TRACE_ID_RE.match(raw_trace)
            else None,
            "step_id": None if must_omit else _redact_meta_optional(raw_corr.get("step_id"), 128),
        }
    else:
        correlation = {}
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
        ):
            if k not in raw_corr:
                continue
            v = raw_corr[k]
            if isinstance(v, str):
                correlation[k] = _redact_meta_optional(v, 32 if k == "trace_id" else 128)
            else:
                correlation[k] = v

    raw_evidence_obj = record.get("evidence")
    raw_evidence: list[Any] = raw_evidence_obj if isinstance(raw_evidence_obj, list) else []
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

    raw_actions_obj = record.get("actions")
    raw_actions: list[Any] = raw_actions_obj if isinstance(raw_actions_obj, list) else []
    actions: list[dict[str, Any]] = []
    if audience not in {"support_export", "benchmark"}:
        for action in raw_actions:
            if not isinstance(action, Mapping):
                continue
            if action.get("tier") == "auto" and (is_tool_crash or is_experimental):
                continue
            copied_action = dict(action)
            if isinstance(copied_action.get("label_fallback"), str):
                copied_action["label_fallback"] = safe_redact_text(
                    copied_action["label_fallback"],
                    strip_paths=strip_paths,
                    strip_memory_addresses=export_safe,
                    strip_identities=export_safe,
                    custom_redactor=custom_redactor,
                ) or str(copied_action.get("id") or "action")
            for ak in ("ui_target", "rerun_from_step"):
                if isinstance(copied_action.get(ak), str):
                    copied_action[ak] = _redact_meta_optional(copied_action[ak], 128)
            actions.append(copied_action)

    raw_repro_ref = (
        record.get("repro_ref")
        if (not must_omit and audience in {"cli_user", "studio_user", "ops_restricted"})
        else None
    )
    repro_ref = (
        safe_redact_text(raw_repro_ref, custom_redactor=custom_redactor)
        if isinstance(raw_repro_ref, str)
        else None
    )

    # P0-N01: Build strictly from empty whitelist dict — NEVER preserve unknown extra keys!
    # All string metadata fields (including producer.tool_version & substage) are redacted AND obey
    # omit/sensitivity!
    raw_outcome_obj = record.get("outcome")
    raw_outcome: Mapping[str, Any] = raw_outcome_obj if isinstance(raw_outcome_obj, Mapping) else {}
    raw_relations_obj = record.get("relations")
    raw_relations: list[Any] = raw_relations_obj if isinstance(raw_relations_obj, list) else []
    raw_terms_obj = record.get("termination_refs")
    raw_terms: list[Any] = raw_terms_obj if isinstance(raw_terms_obj, list) else []
    raw_facts_obj = record.get("facts")
    raw_facts: Mapping[str, Any] = raw_facts_obj if isinstance(raw_facts_obj, Mapping) else {}
    safe_terms: list[str] = []
    if not export_safe and not must_omit:
        for term in raw_terms:
            if isinstance(term, str):
                cleaned_t = _redact_meta_optional(term, 128)
                if cleaned_t:
                    safe_terms.append(cleaned_t)
    projected: dict[str, Any] = {
        "schema_version": record.get("schema_version", 2),
        "occurrence_id": _redact_meta_required(record.get("occurrence_id"), "diag_redacted00", 69),
        # Fingerprint is NEVER recomputed after projection/redaction!
        "fingerprint": record.get("fingerprint"),
        "scope": record.get("scope"),
        "category": record.get("category"),
        "code": code,
        "severity": record.get("severity"),
        "confidence": record.get("confidence"),
        "origin": record.get("origin"),
        "producer": {
            "component": _redact_meta_required(producer.get("component"), "redacted", 64),
            "adapter": _redact_meta_required(producer.get("adapter"), "redacted", 64),
            "tool": _redact_meta_required(producer.get("tool"), "redacted", 64),
            "tool_version": _redact_meta_required(
                producer.get("tool_version"), "redacted", 128, omit_when_sensitive=True
            ),
            "rule_id": _redact_meta_required(producer.get("rule_id"), "redacted", 128),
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
        "termination_refs": safe_terms,
        "relations": [
            {
                "type": r.get("type"),
                "target_occurrence_id": _redact_meta_required(
                    r.get("target_occurrence_id"), "diag_redacted00", 69
                ),
            }
            for r in raw_relations
            if isinstance(r, Mapping)
        ],
        "summary": summary,
        "facts": (
            {}
            if must_omit
            else _sanitize_facts(
                raw_facts,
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
    for opt_key in ("cause_step", "substage", "recovery_start_step"):
        if opt_key in record:
            raw_v = record.get(opt_key)
            if raw_v is None:
                if not must_omit:
                    projected[opt_key] = None
            else:
                cleaned_v = _redact_meta_optional(raw_v, 128, omit_when_sensitive=True)
                if cleaned_v is not None:
                    projected[opt_key] = cleaned_v
    if "message_key" in record:
        raw_mk = record.get("message_key")
        if raw_mk is None:
            projected["message_key"] = None
        else:
            cleaned_mk = _redact_meta_optional(raw_mk, 160, omit_when_sensitive=False)
            if cleaned_mk is not None:
                projected["message_key"] = cleaned_mk
    for opt_list_key in ("blocked_steps", "affected_steps"):
        if isinstance(record.get(opt_list_key), list) and not must_omit:
            cleaned_list = [
                c
                for item in record[opt_list_key]
                if isinstance(item, str)
                and (c := _redact_meta_optional(item, 128, omit_when_sensitive=True))
            ]
            projected[opt_list_key] = cleaned_list
    return _assert_no_leaked_secrets(projected)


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
            raw_v = error[key]
            projected[key] = (
                safe_redact_text(
                    raw_v,
                    strip_paths=strip_paths,
                    strip_memory_addresses=export_safe,
                    strip_identities=export_safe,
                    custom_redactor=custom_redactor,
                )
                if isinstance(raw_v, str)
                else raw_v
            )
    if isinstance(error.get("field_errors"), list):
        projected["field_errors"] = [
            {
                "path": safe_redact_text(
                    str(fe.get("path") or ""),
                    strip_paths=strip_paths,
                    strip_memory_addresses=export_safe,
                    strip_identities=export_safe,
                    custom_redactor=custom_redactor,
                )
                or "redacted",
                "code": safe_redact_text(
                    str(fe.get("code") or ""),
                    strip_paths=strip_paths,
                    strip_memory_addresses=export_safe,
                    strip_identities=export_safe,
                    custom_redactor=custom_redactor,
                )
                or "invalid",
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
            "occurrence_id": safe_redact_text(
                str(raw_diag.get("occurrence_id") or ""),
                strip_paths=strip_paths,
                strip_memory_addresses=export_safe,
                strip_identities=export_safe,
                custom_redactor=custom_redactor,
            )
            or "diag_redacted00",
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
                raw_dv = raw_diag[opt_key]
                if isinstance(raw_dv, str) and opt_key != "rule_maturity":
                    diag[opt_key] = safe_redact_text(
                        raw_dv,
                        strip_paths=strip_paths,
                        strip_memory_addresses=export_safe,
                        strip_identities=export_safe,
                        custom_redactor=custom_redactor,
                    )
                else:
                    diag[opt_key] = raw_dv
        projected["diagnostic"] = diag
    return _assert_no_leaked_secrets(projected)
