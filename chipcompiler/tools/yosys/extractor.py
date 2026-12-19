"""Third-party Yosys ToolDiagnosticExtractor (ECC-side only; zero upstream edits)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from chipcompiler.tools.protocol import ExtractionContext, Finding

_TOP_NOT_FOUND_RE = re.compile(r"Module\s+`?([A-Za-z0-9_$]+)`?\s+not found", re.I)
_SYNTAX_ERR_RE = re.compile(r"ERROR:\s+(.+syntax error.+)", re.I)


class YosysDiagnosticExtractor:
    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        _ = context
        log_text = ""
        if (
            hasattr(source, "stderr_log_path")
            and isinstance(source.stderr_log_path, Path)
            and source.stderr_log_path.is_file()
        ):
            log_text += source.stderr_log_path.read_text(encoding="utf-8", errors="replace")
        if (
            hasattr(source, "stdout_log_path")
            and isinstance(source.stdout_log_path, Path)
            and source.stdout_log_path.is_file()
        ):
            log_text += "\n" + source.stdout_log_path.read_text(encoding="utf-8", errors="replace")
        elif isinstance(source, dict):
            log_text = str(source.get("log_text") or "")

        findings: list[Finding] = []
        if match := _TOP_NOT_FOUND_RE.search(log_text):
            findings.append(
                Finding(
                    rule_id="yosys.top_not_found",
                    rule_version=1,
                    summary=f"Top module '{match.group(1)}' was not found in RTL sources.",
                    canonical_code="synthesis.top_not_found",
                    substage="elaboration",
                    severity="blocker",
                    facts={"top_module": match.group(1)},
                )
            )
        elif match := _SYNTAX_ERR_RE.search(log_text):
            findings.append(
                Finding(
                    rule_id="yosys.rtl_syntax_error",
                    rule_version=1,
                    summary=match.group(1).strip(),
                    canonical_code="synthesis.rtl_error",
                    substage="read_verilog",
                    severity="blocker",
                )
            )
        elif (raw_rc := getattr(source, "raw_returncode", None)) not in (None, 0):
            findings.append(
                Finding(
                    rule_id="yosys.nonzero_exit",
                    rule_version=1,
                    summary=f"Yosys exited with non-zero code {raw_rc}.",
                    canonical_code="tool.unclassified_failure",
                    substage="synthesis",
                    severity="blocker",
                    facts={"returncode": raw_rc},
                )
            )
        return tuple(findings)
