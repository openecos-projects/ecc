"""Project Kepler reports and the original input identities into the step feature."""

import re
from pathlib import Path

from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.layout import KeplerFormalStep
from chipcompiler.tools.lec_result import LecResult
from chipcompiler.utility import json_write
from chipcompiler.utility.path import require_path

_COUNTS = {
    "PIs in circuit 0": "pi_count_golden",
    "PIs in circuit 1": "pi_count_gate",
    "POs in circuit 0": "po_count_golden",
    "POs in circuit 1": "po_count_gate",
    "common inputs": "common_inputs",
    "diff0 inputs": "diff0_inputs",
    "diff1 inputs": "diff1_inputs",
    "common outputs": "common_outputs",
    "diff0 outputs": "diff0_outputs",
    "diff1 outputs": "diff1_outputs",
}
_VERDICT = re.compile(r"Circuits are (?:NOT IDENTICAL|DIFFERENT|IDENTICAL)\b")


def read_log(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def write_feature_summary(
    step: KeplerFormalStep,
    result: LecResult,
    miter: str,
    state: StateEnum,
    runtime_seconds: float,
    peak_memory_mb: float | None,
) -> bool:
    """Keep proof authority with the runner, even if a partial log suggests a verdict."""
    counts: dict[str, int | None] = dict.fromkeys(_COUNTS.values())
    for label, value in re.findall(r"size of ([^:\n]+):[ \t]*(\d+)\s*$", miter, re.MULTILINE):
        if label in _COUNTS:
            counts[_COUNTS[label]] = int(value)
    sat = re.search(r"SAT solver finished:\s*(UNSAT|SAT)\b", miter)
    equiv = read_log(step.report.equiv_status).strip()
    verdict = _VERDICT.search(equiv) or _VERDICT.search(miter)
    payload = {
        "schema_version": 1,
        "step": step.name,
        "lec": {
            "status": result["status"],
            "proven": result["status"] == "proven",
            "verdict": verdict.group() if verdict else None,
            "sat_result": sat.group(1) if sat else None,
            "golden_kind": result["golden_kind"],
            "golden_verilog": result["golden_verilog"],
            "gate_verilog": result["gate_verilog"],
            "golden_sha256": result["golden_sha256"],
            "gate_sha256": result["gate_sha256"],
            **counts,
            "status_message": read_log(step.report.status).strip(),
            "equiv_status_lines": equiv.splitlines(),
        },
        "run": {
            "state": state.value,
            "runtime_seconds": runtime_seconds,
            "peak_memory_mb": peak_memory_mb,
        },
    }
    return json_write(require_path(step.feature.step, "LEC step feature"), payload, indent=2)
