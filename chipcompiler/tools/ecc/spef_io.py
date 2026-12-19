"""SPEF identity is independent of transport compression."""

import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.utility import JsonObject, JsonReadError, json_read_strict
from chipcompiler.utility.compressed_io import open_text_maybe_gzip

RCX_SUMMARY_FILENAME = "rcx_summary.json"


@dataclass(frozen=True)
class RcxSummaryEntry:
    file: str
    stem: str
    compressed: bool
    size_bytes: int
    electrical: dict[str, int | float]


def is_spef_path(path: str | Path) -> bool:
    return Path(path).name.endswith((".spef", ".spef.gz"))


def spef_logical_stem(path: str | Path) -> str:
    return Path(path).name.removesuffix(".gz").removesuffix(".spef")


def _rcx_electrical_summary(row: JsonObject) -> dict[str, int | float]:
    electrical: dict[str, int | float] = {}
    for key in (
        "net_count",
        "ground_capacitance_count",
        "coupling_capacitance_count",
        "resistance_count",
    ):
        count = row.get(key)
        if type(count) is not int or count < 0:
            raise ValueError(f"Invalid RCX {key}: {count}")
        electrical[key] = count
    for key in (
        "ground_capacitance_ff",
        "coupling_capacitance_ff",
        "total_capacitance_ff",
        "total_resistance_ohm",
    ):
        value = row.get_number(key)
        if value is None or value < 0:
            raise ValueError(f"Invalid RCX {key}: {row.get(key)}")
        electrical[key] = float(value) if value else 0.0
    total = electrical["ground_capacitance_ff"] + electrical["coupling_capacitance_ff"]
    if abs(total - electrical["total_capacitance_ff"]) > 1e-5:
        raise ValueError("Inconsistent RCX total capacitance")
    return electrical


def load_rcx_summary(path: Path) -> dict[str, RcxSummaryEntry]:
    """Validate the native v1 summary and index its corners by exact SPEF basename."""
    if path.is_symlink():
        raise ValueError(f"Symlinked RCX summary: {path}")
    try:
        summary = JsonObject(json_read_strict(path))
    except JsonReadError as exc:
        raise ValueError(f"Invalid RCX summary: {path}") from exc
    version = summary.get("schema_version")
    design = summary.get_str("design")
    corners = summary.get("corners")
    if type(version) is not int or version != 1:
        raise ValueError(f"Unsupported RCX summary version: {version}")
    if not design.strip() or not isinstance(corners, list):
        raise ValueError(f"Invalid RCX summary header: {path}")

    entries = {}
    stems = set()
    for raw in corners:
        row = JsonObject(raw)
        corner = row.get_str("corner")
        stem = row.get_str("stem")
        file = row.get_str("file")
        if not is_spef_path(file) or Path(file).name != file:
            raise ValueError(f"Invalid RCX SPEF basename: {file}")
        if not corner.strip() or stem != f"{design}_{corner}" or stem != spef_logical_stem(file):
            raise ValueError(f"Invalid RCX corner for {file}")
        if file in entries or stem in stems:
            raise ValueError(f"Duplicate RCX SPEF corner: {stem}")
        compressed = file.endswith(".gz")
        size = row.get("size_bytes")
        if row.get("compressed") is not compressed or type(size) is not int or size <= 0:
            raise ValueError(f"Invalid RCX SPEF metadata for {file}")
        entries[file] = RcxSummaryEntry(file, stem, compressed, size, _rcx_electrical_summary(row))
        stems.add(stem)
    return entries


def verify_spef_against_summary(
    path: Path, entries: Mapping[str, RcxSummaryEntry]
) -> RcxSummaryEntry:
    """Check writer metadata without scanning or decompressing the SPEF payload."""
    entry = entries.get(path.name)
    if entry is None or path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or invalid RCX SPEF: {path}")
    if path.stat().st_size != entry.size_bytes:
        raise ValueError(f"RCX SPEF size mismatch: {path}")
    if path.suffix == ".gz":
        with path.open("rb", buffering=0) as stream:
            if stream.read(2) != b"\x1f\x8b":
                raise ValueError(f"Invalid gzip header: {path}")
    return entry


def spef_candidates(directory: Path) -> list[Path]:
    """Keep invalid paths visible for per-corner validation against a writer summary."""
    return sorted(path for path in directory.glob("*.spef*") if is_spef_path(path))


def find_spef_files(directory: Path, *, accepted: tuple[Path, ...] = ()) -> list[Path]:
    paths = accepted or tuple(p for p in spef_candidates(directory) if p.is_file())
    stems = set()
    for path in paths:
        stem = spef_logical_stem(path)
        if (
            not is_spef_path(path)
            or path.parent != directory
            or path.is_symlink()
            or not stem
            or stem in stems
        ):
            raise ValueError(f"Invalid or duplicate SPEF corner: {path}")
        stems.add(stem)
    return list(paths)


def published_spefs(directory: Path) -> list[Path]:
    """Use the verified successful response to disambiguate mixed-format workspaces (F17)."""
    from chipcompiler.data.handshake import ResponseStatus, load_verified_response
    from chipcompiler.data.types import AnalysisData

    try:
        return find_spef_files(directory)
    except ValueError:
        response = load_verified_response(directory.parent, require_success=True)
        if response is None or response.status != ResponseStatus.SUCCESS:
            raise
        accepted = response.outputs.get(AnalysisData.PARASITICS)
        if not accepted:
            raise
        return find_spef_files(directory, accepted=accepted)


def resolve_corner_spef(
    rcx_output_dir: Path,
    top_module: str,
    rcx_corner: str,
    temp_token: str,
    *,
    accepted: tuple[Path, ...] = (),
) -> Path:
    stem = f"{top_module}_{rcx_corner}_{temp_token.removesuffix('C')}C"
    for path in find_spef_files(rcx_output_dir, accepted=accepted):
        if spef_logical_stem(path) == stem:
            return path
    if accepted:
        raise ValueError(f"No accepted SPEF for {stem}")
    return rcx_output_dir / f"{stem}.spef"


def supports_gzip_spef(native: object) -> bool:
    supports = getattr(native, "supports_gzip_spef", None)
    return callable(supports) and supports() is True


def init_spef(native, path, *, directory: Path | None = None) -> bool:
    """Older readers need a plain file only for the duration of spef_init."""
    from chipcompiler.utility.gzip import uncompressed_path

    if Path(path).suffix == ".gz" and not supports_gzip_spef(native):
        with uncompressed_path(path, directory=directory) as plain:
            return native.spef_init(plain) is True
    return native.spef_init(path) is True


def read_spef_electrical_summary(spef_path: Path) -> dict | None:
    """Read bounded RC totals without retaining the SPEF's net-level content."""
    from .metrics import (
        _SPEF_RESISTANCE_UNIT_TO_OHM,
        SPEF_CAPACITANCE_UNIT_TO_FF,
        spef_entry_value,
        spef_unit_scale,
    )

    has_header = False
    capacitance_scale = None
    resistance_scale = None
    section = ""
    net_count = 0
    ground_capacitance_ff = 0.0
    coupling_capacitance_ff = 0.0
    resistance_ohm = 0.0
    ground_capacitance_count = 0
    coupling_capacitance_count = 0
    resistance_count = 0

    try:
        with open_text_maybe_gzip(spef_path) as lines:
            for raw_line in lines:
                line = raw_line.strip()
                if not line:
                    continue
                tokens = line.split()
                directive = tokens[0]
                if directive == "*SPEF":
                    has_header = True
                    section = ""
                    continue
                if directive == "*C_UNIT":
                    capacitance_scale = spef_unit_scale(tokens, SPEF_CAPACITANCE_UNIT_TO_FF)
                    continue
                if directive == "*R_UNIT":
                    resistance_scale = spef_unit_scale(tokens, _SPEF_RESISTANCE_UNIT_TO_OHM)
                    continue
                if directive == "*D_NET":
                    if len(tokens) < 3 or spef_entry_value(tokens) is None:
                        return None
                    net_count += 1
                    section = ""
                    continue
                if directive == "*CAP":
                    section = "cap"
                    continue
                if directive == "*RES":
                    section = "res"
                    continue
                if directive == "*END":
                    section = ""
                    continue
                if directive.startswith("*"):
                    continue

                if section == "cap":
                    if len(tokens) not in (3, 4):
                        return None
                    value = spef_entry_value(tokens)
                    if value is None or capacitance_scale is None:
                        return None
                    if len(tokens) == 3:
                        ground_capacitance_ff += value * capacitance_scale
                        ground_capacitance_count += 1
                    else:
                        coupling_capacitance_ff += value * capacitance_scale
                        coupling_capacitance_count += 1
                elif section == "res":
                    if len(tokens) != 4:
                        return None
                    value = spef_entry_value(tokens)
                    if value is None or resistance_scale is None:
                        return None
                    resistance_ohm += value * resistance_scale
                    resistance_count += 1
    except (OSError, UnicodeError, EOFError, zlib.error):
        return None

    if not has_header or capacitance_scale is None or resistance_scale is None:
        return None

    return {
        "net_count": net_count,
        "ground_capacitance_count": ground_capacitance_count,
        "ground_capacitance_ff": round(ground_capacitance_ff, 6),
        "coupling_capacitance_count": coupling_capacitance_count,
        "coupling_capacitance_ff": round(coupling_capacitance_ff, 6),
        "total_capacitance_ff": round(ground_capacitance_ff + coupling_capacitance_ff, 6),
        "resistance_count": resistance_count,
        "total_resistance_ohm": round(resistance_ohm, 6),
    }
