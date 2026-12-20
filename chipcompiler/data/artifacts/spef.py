"""SPEF filenames and logical corner identities across compression formats."""

import zlib
from pathlib import Path

from chipcompiler.data.artifacts.numbers import qor_number
from chipcompiler.utility.compressed_io import open_text_maybe_gzip


def is_spef_path(path: str | Path) -> bool:
    return Path(path).name.endswith((".spef", ".spef.gz"))


def spef_logical_stem(path: str | Path) -> str:
    return Path(path).name.removesuffix(".gz").removesuffix(".spef")


def find_spef_files(directory: Path, *, accepted: tuple[Path, ...] = ()) -> list[Path]:
    paths = accepted or tuple(
        sorted(p for p in directory.glob("*.spef*") if is_spef_path(p) and p.is_file())
    )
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


SPEF_CAPACITANCE_UNIT_TO_FF = {
    "F": 1.0e15,
    "MF": 1.0e12,
    "UF": 1.0e9,
    "NF": 1.0e6,
    "PF": 1.0e3,
    "FF": 1.0,
    "AF": 1.0e-3,
}
_SPEF_RESISTANCE_UNIT_TO_OHM = {
    "OHM": 1.0,
    "KOHM": 1.0e3,
    "MOHM": 1.0e6,
}


def spef_unit_scale(tokens: list[str], units: dict[str, float]) -> float | None:
    if len(tokens) != 3:
        return None
    multiplier = qor_number(tokens[1])
    unit_scale = units.get(tokens[2].upper())
    if multiplier is None or multiplier <= 0 or unit_scale is None:
        return None
    return float(multiplier) * unit_scale


def spef_entry_value(tokens: list[str]) -> float | None:
    value = qor_number(tokens[-1])
    if value is None or value < 0:
        return None
    return float(value)


def read_spef_electrical_summary(spef_path: Path) -> dict | None:
    """Read bounded RC totals without retaining the SPEF's net-level content."""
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
