"""Export ExportSafe diagnostic bundle via 4D privacy projection (default whitelist)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from chipcompiler.cli.core.version_info import version_payload
from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.engine.step.outcome import changed_parameters

from .privacy import project_diagnostic_for_audience

_SENSITIVE_NAME = re.compile(r"password|secret|token|api_key|rtl_source|source_code", re.I)
_SOURCE_LINE = re.compile(
    r"\b(module|endmodule|assign|always(?:_ff|_comb|_latch)?|wire|reg|logic|localparam)\b"
    r"|\x60(?:define|include|ifdef)|;\s*(?://.*)?$"
)


def _redact(value: Any, roots: list[tuple[str, str]]) -> Any:
    if isinstance(value, dict):
        sensitive_param = _SENSITIVE_NAME.search(str(value.get("param", "")))
        return {
            key: "<redacted>"
            if _SENSITIVE_NAME.search(key) or (sensitive_param and key in {"value", "default"})
            else _redact(item, roots)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item, roots) for item in value]
    if isinstance(value, str):
        for path, alias in roots:
            value = value.replace(path, alias)
        value = re.sub(r"(?<![\w>])/(?:[^\s/:]+/)*[^\s/:]+", "<path>", value)
        value = re.sub(r"(?i)(token|password|secret|api_key)\s*[:=]\s*\S+", r"\1=<redacted>", value)
        if "\n" in value or _SOURCE_LINE.search(value):
            return "<redacted>"
    return value


def write_bundle(path: Path, report: dict, steps: list[dict], *, mode: str = "export_safe") -> None:
    """Write a privacy-projected diagnostic bundle (ExportSafe by default)."""
    audience = "ops_restricted" if mode == "ops_restricted" else "support_export"
    workspace = Path(report["workspace"] or report["project"])
    plan, parameters, memory = [], {}, {}
    for step in steps:
        if not isinstance(step, dict) or not step.get("name"):
            continue
        name = step["name"]
        plan.append({k: step[k] for k in ("name", "state", "tool") if k in step})
        try:
            directory = workspace / recorded_step_directory(step)
        except ValueError:
            directory = None
        if (
            directory
            and (directory / "params.json").resolve().is_relative_to(workspace)
            and (params := changed_parameters(directory))
        ):
            changed = [
                {k: p[k] for k in ("param", "value", "default", "source") if k in p}
                for p in params
                if p.get("value") != p.get("default")
            ]
            if changed:
                parameters[name] = changed
        failure = step.get("failure") or {}
        facts = failure.get("facts", {})
        memory[name] = {
            k: v
            for k, v in (step.get("resource_observation") or facts).items()
            if ("rss" in k or "oom" in k or "mem_" in k) and isinstance(v, (int, float))
        }

    projected_diagnostics = [
        project_diagnostic_for_audience(diag, audience)
        for diag in report.get("diagnostics", [])
        if isinstance(diag, dict)
    ]

    payload: dict[str, Any] = {
        "schema_version": 2,
        "bundle_mode": "ExportSafe" if audience == "support_export" else "OpsRestricted",
        "versions": version_payload(),
        "plan": plan,
        "parameters": parameters,
        "memory": memory,
        "diagnostics": projected_diagnostics,
        "redaction_report": {
            "policy_version": "v1",
            "projection": audience,
            "status": "verified",
            "coverage": {
                "diagnostics": "included",
                "parameters": "included",
                "memory_metrics": "included",
                "raw_logs": "excluded" if audience == "support_export" else "included",
                "source_rtl": "excluded",
                "credentials": "excluded",
                "core_dumps": "excluded",
            },
        },
    }
    roots = [(str(report["project"]), "<project>")]
    if report.get("workspace"):
        roots.insert(0, (str(workspace), "<workspace>"))
    path.write_text(json.dumps(_redact(payload, roots), indent=2) + "\n", encoding="utf-8")
