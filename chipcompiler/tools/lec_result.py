#!/usr/bin/env python
"""Publish engine-neutral LEC results and create step directories.

Re-export the shared identity and freshness readers for existing tool clients.
"""

import json
from pathlib import Path

from chipcompiler.data.artifacts.lec import (
    GOLDEN_KINDS as GOLDEN_KINDS,
)
from chipcompiler.data.artifacts.lec import (
    LecResult,
    derive_golden_path,
    input_digest,
    lec_result_is_proven,
    lec_result_status,
    netlist_fields,
    optional_path,
)
from chipcompiler.utility.path import require_path

__all__ = [
    "LecResult",
    "build_lec_step_space",
    "derive_golden_path",
    "input_digest",
    "lec_result_is_proven",
    "lec_result_status",
    "netlist_fields",
    "optional_path",
    "write_step_result",
]


def write_step_result(step, *, proven: bool, golden_kind: str = "netlist") -> LecResult:
    """Write the engine-neutral LEC result JSON for one engine step.

    *golden_kind* (:data:`GOLDEN_KINDS`): what the golden is; RTL for
    ``lec@synthesis``.
    """
    golden = netlist_fields(step.input.golden_verilog, kind=golden_kind)
    gate = netlist_fields(step.input.gate_verilog)
    payload: LecResult = {
        "status": "proven" if proven else "incomplete",
        "golden_kind": golden_kind,
        "golden_verilog": golden["path"],
        "gate_verilog": gate["path"],
        "golden_sha256": golden["sha256"],
        "gate_sha256": gate["sha256"],
        "golden_size_bytes": golden["size_bytes"],
        "gate_size_bytes": gate["size_bytes"],
        "equiv_status": str(getattr(step.report, "equiv_status", None) or ""),
        "status_report": str(getattr(step.report, "status", None) or ""),
    }
    if step.output.json:
        require_path(step.output.json, "LEC result json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
    return payload


def build_lec_step_space(step) -> None:
    """Create every declared directory group of an LEC step."""
    step_directory = require_path(step.directory, "step directory")
    step_directory.mkdir(parents=True, exist_ok=True)
    for group in (
        step.output,
        step.data,
        step.feature,
        step.report,
        step.log,
        step.script,
        step.analysis,
    ):
        directory = getattr(group, "dir", None)
        if directory:
            Path(directory).mkdir(parents=True, exist_ok=True)
