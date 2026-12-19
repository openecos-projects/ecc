"""Third-party Kepler-Formal ToolDiagnosticExtractor (ECC-side only; zero upstream edits).

Eliminates 64 KiB log truncation by reading complete stdout/stderr log files,
respects `--dump-only` (Exported), upstream SEC `PartiallyProved` (exit 1),
and strictly prevents SEC `exit=0` without proof evidence from passing as Equivalent.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from chipcompiler.tools.protocol import ExtractionContext, Finding

KeplerVerdict = Literal[
    "Equivalent",
    "Different",
    "PartiallyProved",
    "Inconclusive",
    "Exported",
    "Error",
]

_PROVEN_MARKERS = (
    "No difference was found.",
    "No binary-defined difference was found.",
    "Circuits are IDENTICAL",
)
_DIFFERENCE_MARKERS = (
    "Difference was found.",
    "Circuits are DIFFERENT",
    "Circuits are NOT IDENTICAL",
)
_PARTIAL_MARKERS = (
    "Partially proved",
    "PARTIALLY_PROVED",
    "Verification: PartiallyProved",
)
_INCONCLUSIVE_MARKERS = (
    "Verification: Inconclusive",
    "SAT solver finished: UNKNOWN",
    "resource limit reached",
    "SEC was inconclusive before completing max_k",
    "SEC was inconclusive up to max_k",
    "SEC verification did not produce a proof or counterexample.",
)


_SIGNAL_CODES: dict[int, str] = {
    4: "tool.illegal_instruction",
    6: "tool.abort",
    7: "tool.bus_error",
    8: "tool.floating_point_exception",
    11: "tool.segfault",
}


@dataclass(frozen=True)
class KeplerClassification:
    verdict: KeplerVerdict
    proven: bool
    canonical_code: str | None
    reason: str
    execution_status: Literal["completed", "failed", "crashed"] = "completed"
    domain_status: Literal["passed", "different", "inconclusive", "unverified", "unknown"] = (
        "passed"
    )
    gate_status: Literal["pass", "fail", "unknown", "not_evaluated"] = "pass"


def classify_kepler_formal_output(
    log_text: str,
    returncode: int | None,
    *,
    argv: Sequence[str] = (),
    signal_number: int | None = None,
) -> KeplerClassification:
    """Authoritative ECC-side classification of kepler-formal complete log + argv + exit code (P0-18
    / P1-N07).

    Strictly separates execution outcome, formal proof verdict, and signoff gate status,
    and emits ONLY registered canonical codes from `eda-errors.v1.json`.
    """
    if signal_number is not None:
        return KeplerClassification(
            verdict="Error",
            proven=False,
            canonical_code=_SIGNAL_CODES.get(signal_number, "step.killed"),
            reason=f"kepler-formal terminated by signal {signal_number}",
            execution_status="crashed",
            domain_status="unknown",
            gate_status="fail",
        )

    is_dump_only = "--dump-only" in argv

    # Difference ALWAYS outranks any proof marker.
    if any(m in log_text for m in _DIFFERENCE_MARKERS):
        return KeplerClassification(
            verdict="Different",
            proven=False,
            canonical_code="formal.not_equivalent",
            reason="kepler-formal found a difference; see the miter log for details",
            execution_status="completed",
            domain_status="different",
            gate_status="fail",
        )

    # Upstream SEC convention: exit code 1 with partial proof marker -> PartiallyProved.
    if any(m in log_text for m in _PARTIAL_MARKERS) or (
        returncode == 1
        and "Verification:" in log_text
        and not any(m in log_text for m in _PROVEN_MARKERS)
    ):
        return KeplerClassification(
            verdict="PartiallyProved",
            proven=False,
            canonical_code="formal.partially_proved",
            reason=(
                "kepler-formal only partially proved equivalence (not full signoff equivalence)."
            ),
            execution_status="completed",
            domain_status="inconclusive",
            gate_status="unknown",
        )

    if any(m in log_text for m in _INCONCLUSIVE_MARKERS) or (
        returncode == 2 and ("SEC" in log_text or "inconclusive" in log_text.lower())
    ):
        return KeplerClassification(
            verdict="Inconclusive",
            proven=False,
            canonical_code="formal.inconclusive",
            reason=(
                "kepler-formal returned an inconclusive verdict "
                "(did not produce a proof or counterexample)."
            ),
            execution_status="completed",
            domain_status="inconclusive",
            gate_status="unknown",
        )

    if is_dump_only and returncode == 0:
        return KeplerClassification(
            verdict="Exported",
            proven=False,
            canonical_code="formal.exported_only",
            reason="kepler-formal completed --dump-only export without running formal proof.",
            execution_status="completed",
            domain_status="unverified",
            gate_status="not_evaluated",
        )

    if returncode not in (None, 0):
        return KeplerClassification(
            verdict="Error",
            proven=False,
            canonical_code="tool.unclassified_failure",
            reason=f"kepler-formal exited with code {returncode}.",
            execution_status="failed",
            domain_status="unknown",
            gate_status="fail",
        )

    if any(m in log_text for m in _PROVEN_MARKERS):
        return KeplerClassification(
            verdict="Equivalent",
            proven=True,
            canonical_code=None,
            reason="",
            execution_status="completed",
            domain_status="passed",
            gate_status="pass",
        )

    # Strict rule: exit=0 without positive proof marker NEVER passes as Equivalent!
    return KeplerClassification(
        verdict="Inconclusive",
        proven=False,
        canonical_code="formal.inconclusive",
        reason="kepler-formal exited 0 without positive equivalence verdict marker.",
        execution_status="completed",
        domain_status="inconclusive",
        gate_status="unknown",
    )


class KeplerFormalDiagnosticExtractor:
    def extract(self, source: Any, context: ExtractionContext) -> tuple[Finding, ...]:
        _ = context
        log_chunks: list[str] = []
        argv: Sequence[str] = ()
        returncode: int | None = None
        signal_number: int | None = None

        if hasattr(source, "stdout_log_path"):
            for p in (source.stdout_log_path, source.stderr_log_path):
                if isinstance(p, Path) and p.is_file():
                    # Unbounded complete file read (eliminates 64 KiB truncation).
                    log_chunks.append(p.read_text(encoding="utf-8", errors="replace"))
            returncode = source.raw_returncode
            signal_number = source.signal_number
            argv = tuple(getattr(source, "argv", ()))
        elif isinstance(source, dict):
            log_chunks.append(str(source.get("log_text") or ""))
            argv = tuple(source.get("argv", ()))
            returncode = source.get("returncode")
            signal_number = source.get("signal_number")

        cls = classify_kepler_formal_output(
            "\n".join(log_chunks),
            returncode,
            argv=argv,
            signal_number=signal_number,
        )
        if cls.verdict == "Equivalent":
            return ()

        severity: Literal["info", "warning", "error", "blocker"] = (
            "info"
            if cls.verdict == "Exported"
            else "warning"
            if cls.verdict in {"PartiallyProved", "Inconclusive"}
            else "blocker"
        )
        return (
            Finding(
                rule_id=f"kepler_formal.{cls.verdict.lower()}",
                rule_version=1,
                summary=cls.reason,
                canonical_code=cls.canonical_code or "tool.unclassified_failure",
                substage="formal_equivalence",
                severity=severity,
                facts={
                    "verdict": cls.verdict,
                    "proven": cls.proven,
                    "execution_status": cls.execution_status,
                    "domain_status": cls.domain_status,
                    "gate_status": cls.gate_status,
                    "returncode": returncode,
                },
            ),
        )
