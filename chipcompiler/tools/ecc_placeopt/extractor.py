"""First-party ecc-placeopt ToolDiagnosticExtractor."""

from __future__ import annotations

from typing import Any

from chipcompiler.runtime.protocol.termination import FATAL_NATIVE_SIGNAL_CODES
from chipcompiler.runtime.spi.tool import ExtractionContext, Finding


class PlaceOptDiagnosticExtractor:
    """Extract structured findings from ecc-placeopt invocation reports."""

    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        _ = context
        signal_number = getattr(source, "signal_number", None)
        if signal_number is not None:
            return (
                Finding(
                    rule_id="placeopt.signal_terminated",
                    rule_version=1,
                    summary=f"ecc-placeopt terminated by signal {signal_number}",
                    canonical_code=FATAL_NATIVE_SIGNAL_CODES.get(signal_number, "step.killed"),
                    severity="error",
                    facts={"signal_number": int(signal_number)},
                ),
            )
        if getattr(source, "timed_out", False):
            return (
                Finding(
                    rule_id="placeopt.timed_out",
                    rule_version=1,
                    summary="ecc-placeopt invocation timed out",
                    canonical_code="step.timed_out",
                    severity="error",
                    facts={},
                ),
            )
        returncode = getattr(source, "raw_returncode", None)
        if returncode not in (None, 0):
            return (
                Finding(
                    rule_id="placeopt.nonzero_exit",
                    rule_version=1,
                    summary=f"ecc-placeopt exited with status {returncode}",
                    canonical_code="tool.unclassified_failure",
                    severity="error",
                    facts={"returncode": int(returncode)},
                ),
            )
        return ()
