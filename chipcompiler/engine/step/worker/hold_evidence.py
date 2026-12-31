"""Seal PlaceOpt's effective settings and parameter receipt for this generation."""

import hashlib
import json
from pathlib import Path

from chipcompiler.analysis.quality.files import MIB, ArtifactTree
from chipcompiler.analysis.quality.parameters.consumption import RECEIPT
from chipcompiler.data.types import ToolName
from chipcompiler.params.evidence import EVIDENCE_FILE
from chipcompiler.storage.generation.verify import write_staged_bytes_nofollow

_EFFECTIVE = Path("analysis/effective-config.json")


def stage_placeopt_evidence(directory: Path, staging: Path, step: str, attempt: str) -> None:
    """Keep only consistent, attempt-bound evidence. No-clock ECC fallback emits none."""
    files = ArtifactTree(directory)
    effective = files.read_bytes(_EFFECTIVE, limit=4 * MIB)
    receipt = files.read_bytes(RECEIPT, limit=4096)
    params = files.read_bytes(EVIDENCE_FILE, limit=MIB)
    if not effective or not receipt or not params:
        return
    observation = json.loads(receipt)
    for document in (observation, json.loads(effective)):
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or document.get("step") != step
            or document.get("attempt_id") != attempt
        ):
            return
    if (
        observation.get("tool") != ToolName.PLACEOPT
        or observation.get("source") != "placeopt.effective_config"
        or observation.get("params_sha256") != hashlib.sha256(params).hexdigest()
        or not isinstance(observation.get("records"), list)
        or not files.unchanged()
    ):
        return
    write_staged_bytes_nofollow(staging, _EFFECTIVE.parts, effective, mode=0o444)
    write_staged_bytes_nofollow(staging, RECEIPT.parts, receipt, mode=0o444)
