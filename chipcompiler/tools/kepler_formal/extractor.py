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
)


@dataclass(frozen=True)
class KeplerClassification:
    verdict: KeplerVerdict
    proven: bool
    canonical_code: str | None
    reason: str


def classify_kepler_formal_output(
    log_text: str,
    returncode: int | None,
    *,
    argv: Sequence[str] = (),
    signal_number: int | None = None,
) -> KeplerClassification:
    """Authoritative ECC-side classification of kepler-formal complete log + argv + exit code."""
    if signal_number is not None:
        return KeplerClassification(
            verdict="Error",
            proven=False,
            canonical_code="tool.segfault" if signal_number == 11 else "step.killed",
            reason=f"kepler-formal terminated by signal {signal_number}",
        )

    is_dump_only = "--dump-only" in argv

    # Difference ALWAYS outranks any proof marker.
    if any(m in log_text for m in _DIFFERENCE_MARKERS):
        return KeplerClassification(
            verdict="Different",
            proven=False,
            canonical_code="formal.equivalence_different",
            reason="kepler-formal found a functional difference between golden and gate designs.",
        )

    # Upstream SEC convention: exit code 1 with partial proof marker -> PartiallyProved.
    if any(m in log_text for m in _PARTIAL_MARKERS) or (
        returncode == 1 and "Verification:" in log_text and not any(m in log_text for m in _PROVEN_MARKERS)
    ):
        return KeplerClassification(
            verdict="PartiallyProved",
            proven=False,
            canonical_code="formal.equivalence_inconclusive",
            reason="kepler-formal only partially proved equivalence (not full signoff equivalence).",
        )

    if any(m in log_text for m in _INCONCLUSIVE_MARKERS):
        return KeplerClassification(
            verdict="Inconclusive",
            proven=False,
            canonical_code="formal.equivalence_inconclusive",
            reason="kepler-formal returned an inconclusive verdict.",
        )

    if is_dump_only and returncode == 0:
        return KeplerClassification(
            verdict="Exported",
            proven=False,
            canonical_code=None,
            reason="kepler-formal completed --dump-only export without running formal proof.",
        )

    if returncode not in (None, 0):
        return KeplerClassification(
            verdict="Error",
            proven=False,
            canonical_code="formal.tool_error",
            reason=f"kepler-formal exited with code {returncode}.",
        )

    if any(m in log_text for m in _PROVEN_MARKERS):
        return KeplerClassification(
            verdict="Equivalent",
            proven=True,
            canonical_code=None,
            reason="",
        )

    # Strict rule: exit=0 without positive proof marker NEVER passes as Equivalent!
    return KeplerClassification(
        verdict="Inconclusive",
        proven=False,
        canonical_code="formal.equivalence_inconclusive",
        reason="kepler-formal exited 0 without positive equivalence verdict marker.",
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
        if cls.verdict in {"Equivalent", "Exported"}:
            return ()

        return (
            Finding(
                rule_id=f"kepler_formal.{cls.verdict.lower()}",
                rule_version=1,
                summary=cls.reason,
                canonical_code=cls.canonical_code or "formal.tool_error",
                substage="formal_equivalence",
                severity="blocker",
                facts={"verdict": cls.verdict, "returncode": returncode},
            ),
        )
