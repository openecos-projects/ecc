from pathlib import Path

from chipcompiler.data.step import StepDirectories
from chipcompiler.engine.signoff.qor_truth import read_checker_evidence
from chipcompiler.engine.snapshot.limits import CHECKLIST_READ_MAX_BYTES


def checker_evidence(
    root: Path, step: dict, design: str, *, directories: StepDirectories | None = None
) -> dict:
    return read_checker_evidence(
        root, step, design, directories=directories, max_bytes=CHECKLIST_READ_MAX_BYTES
    )
