"""RFC 8785 JSON Canonicalization Scheme (JCS) and authoritative ECOS fingerprints.

Matches `@ecos/error-core/src/jcs.ts` byte-for-byte across Python and TypeScript.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any


MAX_SAFE_INTEGER = (1 << 53) - 1  # 9007199254740991


def _format_jcs_number(value: int | float) -> str:
    """Format JSON number strictly per RFC 8785 §3.2.2.3 (ES2015 Number::toString).

    Rejects non-finite floats (NaN/Infinity) and integers outside IEEE-754 safe integer
    range [-(2^53 - 1), 2^53 - 1] to guarantee bit-for-bit Python <-> TypeScript parity.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise ValueError(
                f"JCS integer {value} exceeds IEEE-754 safe integer range (+/-{MAX_SAFE_INTEGER})"
            )
        return str(value)
    if not math.isfinite(value):
        raise ValueError("JCS does not permit NaN or Infinity numbers")
    if value == 0.0:
        return "0"

    negative = value < 0.0
    abs_val = -value if negative else value
    # Python repr(float) uses David Gay's shortest-roundtrip representation matching ES2015.
    raw = repr(abs_val).lower()
    if "e" in raw:
        mant_str, exp_str = raw.split("e", 1)
        exp = int(exp_str)
    else:
        mant_str = raw
        exp = 0

    if "." in mant_str:
        int_part, frac_part = mant_str.split(".", 1)
        digits = int_part + frac_part
        # n = number of digits before decimal point in 0.<digits> * 10^n
        n = len(int_part) + exp
    else:
        digits = mant_str
        n = len(mant_str) + exp

    # Strip leading zeros (e.g. 0.005 -> digits="0005", n=1 -> digits="5", n=-2)
    stripped_leading = digits.lstrip("0")
    n -= len(digits) - len(stripped_leading)
    # Strip trailing zeros to get minimal significant digits k
    digits = stripped_leading.rstrip("0")
    k = len(digits)

    if k <= n <= 21:
        formatted = digits + ("0" * (n - k))
    elif 0 < n <= 21:
        formatted = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        formatted = "0." + ("0" * (-n)) + digits
    else:
        mant = digits if k == 1 else f"{digits[0]}.{digits[1:]}"
        e = n - 1
        sign = "+" if e >= 0 else "-"
        formatted = f"{mant}e{sign}{abs(e)}"

    return f"-{formatted}" if negative else formatted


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
