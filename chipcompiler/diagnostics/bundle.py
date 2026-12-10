"""Export selected diagnostic evidence to one explicitly named file."""

import json
import re
from pathlib import Path

from chipcompiler.cli.core.version_info import version_payload
from chipcompiler.data.step.directories import recorded_step_directory
from chipcompiler.engine.step.outcome import changed_parameters

_SENSITIVE_NAME = re.compile(r"password|secret|token|api_key|rtl_source|source_code", re.I)
_SOURCE_LINE = re.compile(
    r"\b(module|endmodule|assign|always(?:_ff|_comb|_latch)?|wire|reg|logic|localparam)\b"
    r"|\x60(?:define|include|ifdef)|;\s*(?://.*)?$"
)


def _redact(value, roots):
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


def write_bundle(path: Path, report: dict, steps: list[dict]) -> None:
    workspace = Path(report["workspace"] or report["project"])
    plan, parameters, memory, excerpts = [], {}, {}, {}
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
        excerpts[name] = [
            line["text"][:240] for line in failure.get("evidence", [])[-5:] if line.get("text")
        ]
    payload = {
        "schema_version": 1,
        "versions": version_payload(),
        "plan": plan,
        "parameters": parameters,
        "memory": memory,
        "log_excerpts": excerpts,
        "diagnostics": report["diagnostics"],
    }
    roots = [(report["project"], "<project>")]
    if report["workspace"]:
        roots.insert(0, (str(workspace), "<workspace>"))
    path.write_text(json.dumps(_redact(payload, roots), indent=2) + "\n", encoding="utf-8")
