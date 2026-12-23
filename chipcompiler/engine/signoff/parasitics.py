"""Verify the RCX handoff between a bounded flow and its signoff package."""

import gzip
import hashlib
import zlib
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data import StateEnum, StepEnum
from chipcompiler.data.handshake import UpstreamResponse, load_response
from chipcompiler.data.handshake.stale import current_response
from chipcompiler.data.types import FLOW_STEP_POLICIES, AnalysisData
from chipcompiler.engine.signoff.lineage import ResolvedLineageStep
from chipcompiler.tools.ecc.spef_io import published_spefs, spef_logical_stem


@dataclass(frozen=True, slots=True)
class RcxHandoff:
    # The directory identifies the inherited input; the attempt is the live supplier's.
    current: UpstreamResponse
    supplier: str
    mismatch: str = ""

    def invalidates(self, step: str, state: object) -> bool:
        """A handoff mismatch also affects consumers without receipts."""
        if not self.mismatch or state != StateEnum.Success.value:
            return False
        policy = FLOW_STEP_POLICIES.get(step)
        return policy is not None and AnalysisData.PARASITICS in policy.requires | policy.uses


def _spef_digest(path: Path) -> str:
    """Hash logical SPEF content, independent of transport compression."""
    with gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _spef_digests(step_dir: Path) -> dict[str, str]:
    return {
        spef_logical_stem(path): _spef_digest(path) for path in published_spefs(step_dir / "output")
    }


def verify_rcx_handoff(
    local: Path, parent: ResolvedLineageStep, *, declared_spef: Path | None = None
) -> RcxHandoff:
    """Without local RCX, a declared SPEF supplies every corner before inherited outputs."""
    current = current_response(parent.step_dir)
    attempt = current.attempt_id if current and current.step == StepEnum.RCX.value else None
    source = UpstreamResponse(local.name, attempt)
    supplier = f"{parent.workspace_id}/{parent.step_dir.name}"
    try:
        if declared_spef is not None:
            digest = _spef_digest(declared_spef)
            packaged = published_spefs(parent.step_dir / "output")
            if not packaged:
                return RcxHandoff(source, supplier, "No packaged RCX SPEF to match declared SPEF")
            if any(_spef_digest(path) != digest for path in packaged):
                return RcxHandoff(source, supplier, "Declared SPEF SHA-256 mismatch")
            return RcxHandoff(source, supplier)
        inherited = load_response(local)
        if inherited and inherited.attempt_id != attempt:
            return RcxHandoff(source, supplier, "Inherited RCX attempt is no longer current")
        spefs = _spef_digests(local)
        if spefs and spefs != _spef_digests(parent.step_dir):
            return RcxHandoff(source, supplier, "Inherited SPEF file set or SHA-256 mismatch")
    except (OSError, ValueError, EOFError, zlib.error):
        if declared_spef is not None:
            return RcxHandoff(source, supplier, "Cannot verify declared SPEF against RCX outputs")
        return RcxHandoff(source, supplier, "Cannot verify inherited RCX evidence")
    return RcxHandoff(source, supplier)
