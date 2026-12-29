"""Third-party KLayout ToolDiagnosticExtractor (ECC-side only; zero upstream edits)."""

from typing import Any

from chipcompiler.runtime.spi.tool import ExtractionContext, Finding


class KLayoutDiagnosticExtractor:
    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        _ = context
        rc = getattr(source, "raw_returncode", None)
        if rc not in (None, 0):
            return (
                Finding(
                    rule_id="klayout.nonzero_exit",
                    rule_version=1,
                    summary=f"KLayout exited with non-zero code {rc}.",
                    canonical_code="tool.unclassified_failure",
                    substage="layout_render",
                    severity="error",
                    facts={"returncode": rc},
                ),
            )
        return ()
