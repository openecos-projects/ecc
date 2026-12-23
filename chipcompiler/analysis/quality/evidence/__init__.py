"""Bounded evidence from already-produced step artifacts."""

from chipcompiler.analysis.quality.evidence.physical import physical
from chipcompiler.analysis.quality.evidence.power import power
from chipcompiler.analysis.quality.evidence.stages import trajectory
from chipcompiler.analysis.quality.reader import Workspace


def analyze_evidence(ws: Workspace, *, summary_only: bool = False) -> dict:
    """Omit spatial analysis and detailed artifacts when assessing history."""
    checks = physical(ws, summary_only=summary_only)
    energy = power(ws)
    stages, units = trajectory(ws, checks, energy, summary_only=summary_only)
    return {
        "physical": checks,
        "stages": stages,
        "units": units,
        "power": energy,
    }
