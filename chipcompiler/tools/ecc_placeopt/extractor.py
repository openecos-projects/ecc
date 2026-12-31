"""Map trusted result observations and untrusted log evidence to ECC diagnostics."""

import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from chipcompiler.runtime.protocol.invocation import InvocationReport
from chipcompiler.runtime.spi.tool import ExtractionContext, Finding
from chipcompiler.utility.json import json_read_strict

RULES_FILE = Path(__file__).with_name("diagnostic-rules.v1.json")


def load_placeopt_local_rules() -> dict[str, dict[str, Any]]:
    return json_read_strict(RULES_FILE)["rules"]


_PATTERNS = {
    "gpu_init_failure": (
        r"GpuInitFailure|CUDA initialization (?:error|failed)"
        r"|cudaErrorInitializationError"
    ),
    "gpu_oom": r"GpuOom|CUDA out of memory|cudaErrorMemoryAllocation",
    "placement_infeasible": r"PlacementInfeasible|placement infeasible|density infeasible",
    "numerical_divergence": r"NumericalDivergence|numerical divergence",
    "missing_min_corner": r"MissingMinCorner|missing min(?:imum)? corner|requires? --min-lib",
    "captable_load_error": (
        r"CapTableLoadError|failed to load .*capt(?:ab|bl)"
        r"|--(?:early-(?:res-)?)?captbl file does not exist"
    ),
    "detailed_route_handoff": "detailed_route_handoff",
    "post_dr_spef_eco": "post_dr_spef_eco",
    "unauthorized_rc_fallback": "unauthorized RC fallback",
    "detailed_route_failed": "detailed_route_failed",
}
_MATCH = re.compile("|".join(f"(?P<{k}>{v})" for k, v in _PATTERNS.items()), re.IGNORECASE)


def _logs(source: InvocationReport | Mapping[str, Any]) -> Iterator[str]:
    if isinstance(source, Mapping):
        for key in ("stdout", "stderr", "log"):
            yield from str(source.get(key, "")).splitlines()
        return
    if source.raw_returncode == 0 and source.tool_result_status in {"ok", "not_expected"}:
        return
    for path in (source.stderr_log_path, source.stdout_log_path):
        if path.is_file():
            with path.open(encoding="utf-8", errors="replace") as stream:
                yield from stream


class PlaceOptDiagnosticExtractor:
    def extract(
        self, source: InvocationReport | Mapping[str, Any], context: ExtractionContext
    ) -> tuple[Finding, ...]:
        payload = source if isinstance(source, Mapping) else source.tool_result or {}
        rules = context.local_rules or load_placeopt_local_rules()
        findings: list[Finding] = []
        for obs in payload.get("observations", []):
            if not isinstance(obs, Mapping) or not obs.get("rule_id"):
                continue
            rule = str(obs["rule_id"])
            if rule == "placeopt.run.summary":
                continue
            findings.append(
                Finding(
                    rule_id=rule,
                    rule_version=int(obs.get("rule_version", 1)),
                    summary=str(obs.get("summary") or rule),
                    canonical_code=rules.get(rule, {}).get("canonical_code"),
                    substage=obs.get("substage"),
                    severity=obs.get("severity", "error"),
                    facts=obs.get("facts", {}),
                )
            )
        if findings:
            return tuple(findings)
        exc = str(payload.get("exception_type", ""))
        seen: set[str] = set()
        for line in _evidence(exc, source):
            match = _MATCH.search(line)
            if not match or not match.lastgroup or match.lastgroup in seen:
                continue
            name = match.lastgroup
            seen.add(name)
            rule = "placeopt.gpu.oom" if name == "gpu_oom" else f"placeopt.{name}"
            findings.append(
                Finding(
                    rule_id=rule,
                    rule_version=1,
                    canonical_code=rules[rule]["canonical_code"],
                    summary=str(payload.get("message") or line.strip())[:512],
                    substage=payload.get("phase"),
                    confidence="confirmed" if exc else "likely",
                    severity="error" if name == "gpu_init_failure" else "blocker",
                    facts={
                        "solver_started": payload.get("solver_started"),
                        "phase": payload.get("phase"),
                    },
                )
            )
        return tuple(findings)


def _evidence(exc: str, source: InvocationReport | Mapping[str, Any]) -> Iterator[str]:
    if exc:
        yield exc
    else:
        yield from _logs(source)
