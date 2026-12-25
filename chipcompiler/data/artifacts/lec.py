"""Read-only netlist identities and freshness of structured LEC results.

Inserted checks and post-route LEC share the same result contract. An RTL
golden is identified by all source files and headers read through it.
"""

import hashlib
import os
from pathlib import Path
from typing import TypedDict

from chipcompiler.utility import file_digest, json_read
from chipcompiler.utility.rtl_inputs import rtl_input_files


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
    if type(recorded_size) is not int:
        return False
    kind = str(data.get("golden_kind", "netlist")) if role == "golden" else "netlist"
    path = root / recorded_path
    try:
        if not path.is_file():
            return False
        if expected_path:
            expected = root / expected_path
            if path.resolve(strict=True) != expected.resolve(strict=True):
                if not _is_same_step_generation_artifact(path, expected):
                    return False
                if input_digest(expected, kind=kind) != (recorded_sha, recorded_size):
                    return False
    except (OSError, ValueError):
        return False
    return input_digest(path, kind=kind) == (recorded_sha, recorded_size)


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
