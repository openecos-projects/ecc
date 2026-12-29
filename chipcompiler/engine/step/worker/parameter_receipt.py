"""Collect optional observation metadata from this worker's native stdout only."""

import os
import stat
from pathlib import Path

from chipcompiler.analysis.quality.files import MIB, ArtifactTree, open_directory
from chipcompiler.analysis.quality.parameters.consumption import RECEIPT, build_receipt
from chipcompiler.params.evidence import EVIDENCE_FILE
from chipcompiler.storage.generation.verify import write_staged_bytes_nofollow


def _appended(directory: Path, log: Path, start: os.stat_result) -> bytes | None:
    # capture_stdio_to_file appends to an existing log. Its previous contents
    # can describe another generation even when the step and settings agree.
    path = log.relative_to(directory)
    with open_directory(directory, path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(fd)
        size = before.st_size - start.st_size
        if (
            not os.path.samestat(start, before)
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or not 0 < size <= 16 * MIB
        ):
            return None
        raw = os.pread(fd, size, start.st_size)
        after = os.fstat(fd)
        if len(raw) != size or before.st_ctime_ns != after.st_ctime_ns:
            return None
        return raw
    finally:
        os.close(fd)


def stage_receipt(
    directory: Path, log: Path, start: os.stat_result, attempt: str, staging: Path
) -> None:
    raw = _appended(directory, log, start)
    if not raw:
        return
    files = ArtifactTree(directory)
    params = files.read_bytes(EVIDENCE_FILE, limit=MIB)
    if not params:
        return
    receipt = build_receipt(attempt, params, raw)
    if receipt and files.unchanged():
        write_staged_bytes_nofollow(staging, RECEIPT.parts, receipt, mode=0o444)
