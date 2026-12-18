"""RFC 8785 JSON Canonicalization Scheme (JCS) and authoritative ECOS fingerprints.

Matches `@ecos/error-core/src/jcs.ts` byte-for-byte across Python and TypeScript.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any


def _format_jcs_number(value: int | float) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValueError("JCS does not permit NaN or Infinity numbers")
    if value == 0.0:
        return "0"
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    # Python repr(float) uses David Gay's shortest-roundtrip representation matching ES6
    # for standard floats; normalize exponent format to match JS (e.g. e+21 / e-7).
    raw = repr(value)
    if "e" in raw or "E" in raw:
        mantissa, exp_str = raw.lower().split("e", 1)
        exp = int(exp_str)
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        sign = "+" if exp >= 0 else "-"
        return f"{mantissa}e{sign}{abs(exp)}"
    return raw


def _jcs_escape_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def jcs_canonicalize(value: Any) -> str:
    """Serialize *value* per RFC 8785 JCS (UTF-16 code-unit sorted keys, compact JSON)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _format_jcs_number(value)
    if isinstance(value, str):
        return _jcs_escape_string(value)
    if isinstance(value, Mapping):
        items = sorted(
            ((str(k), v) for k, v in value.items()),
            key=lambda pair: pair[0].encode("utf-16-be"),
        )
        encoded = ",".join(f"{_jcs_escape_string(k)}:{jcs_canonicalize(v)}" for k, v in items)
        return "{" + encoded + "}"
    if isinstance(value, Sequence):
        encoded = ",".join(jcs_canonicalize(item) for item in value)
        return "[" + encoded + "]"
    raise TypeError(f"Unsupported value type for JCS canonicalization: {type(value).__name__}")


def compute_diagnostic_fingerprint(
    *,
    code: str,
    scope: str,
    canonical_step_token: str | None = None,
    tool_name: str | None = None,
    substage: str | None = None,
    termination_signal_or_type: str | None = None,
    normalized_public_fact_signature: Mapping[str, Any] | str | None = None,
) -> str:
    """Compute the authoritative 32-hex v2 diagnostic fingerprint.

    Strict 7-tuple matching `@ecos/error-core`:
      [code, scope, canonical_step_token, tool_name, substage,
       termination_signal_or_type, normalized_public_fact_signature]
    Never includes rule_id, tool_version, or private design identifiers.
    """
    payload = [
        code,
        scope,
        canonical_step_token or "",
        tool_name or "",
        substage or "",
        termination_signal_or_type or "",
        dict(normalized_public_fact_signature)
        if isinstance(normalized_public_fact_signature, Mapping)
        else normalized_public_fact_signature,
    ]
    digest = hashlib.sha256(jcs_canonicalize(payload).encode("utf-8")).hexdigest()
    return f"v2:{digest[:32]}"


def compute_security_digest_jcs(payload: Any) -> str:
    """Compute full 256-bit (64-hex) SHA-256 over RFC 8785 JCS canonical form."""
    return hashlib.sha256(jcs_canonicalize(payload).encode("utf-8")).hexdigest()
