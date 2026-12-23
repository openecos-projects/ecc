"""Bind native options to successful Sizer Hold invocations before publication."""

import math
import os
import re
import stat
from pathlib import Path

from chipcompiler.analysis.quality.files import MIB, ArtifactTree, open_directory
from chipcompiler.analysis.quality.parameters.consumption import RECEIPT, build_hold_receipt
from chipcompiler.analysis.quality.reader import identifier, records
from chipcompiler.data.types import ToolName
from chipcompiler.params.evidence import EVIDENCE_FILE
from chipcompiler.storage.generation.verify import write_staged_bytes_nofollow

_OPTIONS = b"----------- Report Options -----------"
_DESIGN = b"--------- Design Information ---------"
_MARGIN = re.compile(rb"Hold margin\s*:\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?) ns")


def _inputs(output: bytes) -> dict[str, str | float]:
    """A post-route SPEF fallback is not a measurement of the requested RC mode."""
    if output.count(_OPTIONS) != 1 or output.count(_DESIGN) != 1:
        return {}
    header, _, body = output.partition(_OPTIONS)
    if _DESIGN not in body:
        return {}
    fields: dict[str, str | float] = {}
    modes = [s for s in header.splitlines() if s.startswith(b"Parasitics mode:")]
    if len(modes) == 1:
        mode = modes[0].removeprefix(b"Parasitics mode:").strip()
        if mode in (b"placement", b"global_routing"):
            fields["rc_mode"] = mode.decode("ascii")
    margins = [s for s in body.partition(_DESIGN)[0].splitlines() if s.startswith(b"Hold margin")]
    if len(margins) == 1 and (match := _MARGIN.fullmatch(margins[0])):
        margin = float(match[1])
        if math.isfinite(margin):
            fields["hold_margin"] = margin
    return fields


def _completed(terms: object, attempt: str) -> set[str]:
    completed: set[str] = set()
    rows = records(terms)
    if not isinstance(terms, list) or len(terms) != len(rows):
        return set()
    for term in rows:
        name = term.get("invocation_id")
        if (
            not identifier(name)
            or name in completed
            or term.get("attempt_id") != attempt
            or term.get("tool_id") != ToolName.SIZER
            or type(term.get("raw_returncode")) is not int
            or term["raw_returncode"] != 0
            or term.get("timed_out") is not False
            or term.get("signal_number") is not None
            or term.get("tool_result_status") != "ok"
        ):
            return set()
        completed.add(name)
    return completed


def stage_hold_receipt(
    directory: Path, staging: Path, attempt: str, started_ns: int, terms: object
) -> None:
    """Use only the per-invocation logs of the Hold passes committed by this attempt.

    Sizer's setup and DRV passes also print Hold defaults. The combined step log
    may contain those, prior attempts, and discarded retries.
    """
    complete = _completed(terms, attempt)
    if not complete:
        return
    proof = ArtifactTree(staging)
    files = ArtifactTree(directory)
    # Require a one-to-one correspondence between native exits and the staged
    # reports. A missing second Hold report must not validate the first alone.
    with open_directory(staging, Path("tools")) as root:
        groups = os.listdir(root)
    seen: set[str] = set()
    names: list[str] = []
    for group in groups:
        if not identifier(group):
            return
        with open_directory(staging, Path("tools") / group) as passes:
            ids = os.listdir(passes)
        if seen.intersection(ids):
            return
        seen.update(ids)
        if group == "hold":
            names = ids
    if not names or seen != complete:
        return
    observed = []
    for name in names:
        result = proof.read_json(Path("tools/hold") / name / "tool-result.v1.json", limit=MIB)
        if (
            not isinstance(result, dict)
            or result.get("schema_version") != 1
            or result.get("pass_id") != "hold"
            or result.get("tool_id") != ToolName.SIZER
            or result.get("status") != "ok"
            or result.get("invocation_id") != name
            or result.get("attempt_id") != attempt
        ):
            return
        log = Path("log") / name / "stdout.log"
        with open_directory(directory, log.parent) as parent:
            info = os.stat(log.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime_ns < started_ns:
            return
        raw = files.read_bytes(log, limit=16 * MIB)
        if not raw:
            return
        observed.append(_inputs(raw))
    params = files.read_bytes(EVIDENCE_FILE, limit=MIB)
    receipt = build_hold_receipt(attempt, params, observed) if params else None
    if receipt and files.unchanged() and proof.unchanged():
        write_staged_bytes_nofollow(staging, RECEIPT.parts, receipt, mode=0o444)
