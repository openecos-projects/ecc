#!/usr/bin/env python
"""The LEC step mechanics shared beyond the engine package.

Every LEC step (inserted ``lec@<step>`` checks and post_route_lec) shares the
same netlist identity rules, result JSON contract, and step-space layout: a
``status`` verdict plus the golden/gate netlist identities (path, sha256,
size). Freshness re-verifies the recorded identities against the files on
disk, so a stale proof can never pass as current — shared here by the engine
and the signoff/analysis consumers. An RTL golden (``lec@synthesis``,
``golden_kind`` ``rtl`` or ``rtl_filelist``) is identified by every file
reading it reads (:func:`input_digest`).
"""

import hashlib
import json
import os
from pathlib import Path
from typing import TypedDict

from chipcompiler.utility import file_digest, json_read
from chipcompiler.utility.path import require_path
from chipcompiler.utility.rtl_inputs import rtl_input_files

__all__ = [
    "LecResult",
    "build_lec_step_space",
    "derive_golden_path",
    "input_digest",
    "lec_result_is_proven",
    "lec_result_status",
    "netlist_fields",
    "optional_path",
    "write_step_result",
]


def optional_path(path: Path | str | None) -> Path | None:
    return Path(path) if path else None


def derive_golden_path(gate_verilog: Path | str | None) -> Path | None:
    """The golden netlist path derived from the gate's ``*_golden`` naming."""
    if not gate_verilog:
        return None
    gate = Path(gate_verilog)
    if gate.name.endswith(".v.gz"):
        return gate.with_name(gate.name.removesuffix(".v.gz") + "_golden.v.gz")
    return gate.with_name(f"{gate.stem}_golden{gate.suffix or '.v'}")


#: What a result's golden is (``golden_kind``): a netlist, an RTL file, or
#: an RTL filelist, whatever its name.
GOLDEN_KINDS = ("netlist", "rtl", "rtl_filelist")


def input_digest(path: Path | str | None, *, kind: str = "netlist") -> tuple[str, int] | None:
    """The sha256 and size identifying one LEC input of *kind* (:data:`GOLDEN_KINDS`).

    A netlist is its own content. RTL covers every file reading it reads
    (:func:`~chipcompiler.utility.rtl_inputs.rtl_input_files`), each named
    relative to *path*, so editing a source or header it reaches changes the
    identity; None when they cannot be identified or *kind* is unknown.
    """
    if not path or kind == "netlist":
        return file_digest(path)
    if kind not in GOLDEN_KINDS:
        return None
    try:
        files = rtl_input_files(str(path), filelist=kind == "rtl_filelist")
    except (OSError, ValueError):
        return None
    base_dir = os.path.dirname(os.path.abspath(path))
    combined = hashlib.sha256()
    size_bytes = 0
    for file in files:
        digest = file_digest(file)
        if digest is None:
            return None
        combined.update(f"{os.path.relpath(file, base_dir)}\0{digest[0]}\n".encode())
        size_bytes += digest[1]
    return combined.hexdigest(), size_bytes


def netlist_fields(path: Path | str | None, *, kind: str = "netlist") -> dict:
    """The result-contract identity fields for one LEC input."""
    digest = input_digest(path, kind=kind)
    return {
        "path": str(path or ""),
        "sha256": digest[0] if digest else "",
        "size_bytes": digest[1] if digest else 0,
    }


class LecResult(TypedDict):
    status: str
    golden_kind: str
    golden_verilog: str
    gate_verilog: str
    golden_sha256: str
    gate_sha256: str
    golden_size_bytes: int
    gate_size_bytes: int
    equiv_status: str
    status_report: str


def write_step_result(step, *, proven: bool, golden_kind: str = "netlist") -> LecResult:
    """Write the engine-neutral LEC result JSON for one engine step.

    *golden_kind* (:data:`GOLDEN_KINDS`): what the golden is; RTL for
    ``lec@synthesis``.
    """
    golden = netlist_fields(step.input.golden_verilog, kind=golden_kind)
    gate = netlist_fields(step.input.gate_verilog)
    payload: LecResult = {
        "status": "proven" if proven else "incomplete",
        "golden_kind": golden_kind,
        "golden_verilog": golden["path"],
        "gate_verilog": gate["path"],
        "golden_sha256": golden["sha256"],
        "gate_sha256": gate["sha256"],
        "golden_size_bytes": golden["size_bytes"],
        "gate_size_bytes": gate["size_bytes"],
        "equiv_status": str(getattr(step.report, "equiv_status", None) or ""),
        "status_report": str(getattr(step.report, "status", None) or ""),
    }
    if step.output.json:
        require_path(step.output.json, "LEC result json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
    return payload


def build_lec_step_space(step) -> None:
    """Create every declared directory group of an LEC step."""
    step_directory = require_path(step.directory, "step directory")
    step_directory.mkdir(parents=True, exist_ok=True)
    for group in (
        step.output,
        step.data,
        step.feature,
        step.report,
        step.log,
        step.script,
        step.analysis,
    ):
        directory = getattr(group, "dir", None)
        if directory:
            Path(directory).mkdir(parents=True, exist_ok=True)


def lec_result_status(
    path: Path | str | None,
    *,
    golden_verilog: Path | str | None = None,
    gate_verilog: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> str:
    if not path or not Path(path).is_file():
        return "missing"
    data = json_read(path)
    if not isinstance(data, dict) or data.get("status") != "proven":
        return "incomplete"
    root = Path(base_dir or ".")
    if not _netlist_is_current(data, "golden", golden_verilog, root):
        return "stale"
    if not _netlist_is_current(data, "gate", gate_verilog, root):
        return "stale"
    return "proven"


def lec_result_is_proven(
    path: Path | str | None,
    *,
    golden_verilog: Path | str | None = None,
    gate_verilog: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> bool:
    return (
        lec_result_status(
            path,
            golden_verilog=golden_verilog,
            gate_verilog=gate_verilog,
            base_dir=base_dir,
        )
        == "proven"
    )


def _netlist_is_current(
    data: dict,
    role: str,
    expected_path: Path | str | None,
    root: Path,
) -> bool:
    recorded_path = data.get(f"{role}_verilog")
    recorded_sha = data.get(f"{role}_sha256")
    recorded_size = data.get(f"{role}_size_bytes")
    if not isinstance(recorded_path, str) or not isinstance(recorded_sha, str):
        return False
    same_location = True
    if expected_path:
        same_location = _same_path(recorded_path, expected_path)
        if not same_location and not _is_same_step_generation_artifact(
            recorded_path, expected_path
        ):
            return False
    kind = str(data.get("golden_kind", "netlist")) if role == "golden" else "netlist"
    digest = input_digest(recorded_path, kind=kind)
    if digest is None or digest != (recorded_sha, recorded_size):
        return False
    if expected_path and not same_location:
        expected_digest = input_digest(expected_path, kind=kind)
        if expected_digest is None or expected_digest != (recorded_sha, recorded_size):
            return False
    return True


def _same_path(left: Path | str, right: Path | str) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return False


def _strip_generation_segment(path: Path) -> tuple[Path, tuple[str, ...]] | None:
    """Split ``<step>/.generations/<id>/output/<rel...>`` into ``(<step>, ('output', ...))``."""
    parts = path.parts
    for idx, part in enumerate(parts):
        if part == ".generations" and idx + 2 < len(parts) and parts[idx + 2] == "output":
            step_root = Path(*parts[:idx]) if idx > 0 else Path(".")
            return step_root, parts[idx + 2 :]
    return None


def _is_same_step_generation_artifact(left: Path | str, right: Path | str) -> bool:
    """Return True when one path is ``<step>/output/<rel>`` and the other is
    ``<step>/.generations/<attempt_id>/output/<rel>`` under the same step directory.
    """
    try:
        left_res = Path(left).resolve()
        right_res = Path(right).resolve()
    except OSError:
        return False
    for gen_path, mat_path in ((left_res, right_res), (right_res, left_res)):
        parsed = _strip_generation_segment(gen_path)
        if parsed is None:
            continue
        step_root, rel_parts = parsed
        if mat_path == step_root.joinpath(*rel_parts):
            return True
    return False
