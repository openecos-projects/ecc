"""Capture committed actions once on success, never during an analysis refresh."""

import gzip
import re
import zlib
from math import ceil
from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import WorkspaceStep

ACTION_STEPS = {StepEnum.PLACEMENT, StepEnum.CTS, StepEnum.ROUTING}
_COMPONENT = re.compile(r"^-\s+(\S+)\s+(\S+)")
_POSITION = re.compile(r"\+\s+(PLACED|FIXED|COVER)\s+\(\s*(-?\d+)\s+(-?\d+)\s*\)\s+(\w+)")
Cell = tuple[str, str, int, int, str]


def _components(path: Path) -> tuple[str, int, dict[str, Cell]]:
    """Read only the COMPONENTS section of ECC DEF output. Reject partial parses."""
    cells: dict[str, Cell] = {}
    name = ""
    dbu = 0
    expected = None
    entry = ""
    with gzip.open(path, "rt") if path.suffix == ".gz" else path.open() as stream:
        for line in stream:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if expected is None:
                if not name and re.fullmatch(r"DESIGN\s+\S+\s*;", line):
                    name = line.split()[1]
                elif line.startswith("UNITS DISTANCE MICRONS "):
                    dbu = int(line.split()[3])
                elif line.startswith("COMPONENTS "):
                    expected = int(line.split()[1])
                continue
            if line == "END COMPONENTS":
                if not entry and name and dbu > 0 and len(cells) == expected:
                    return name, dbu, cells
                break
            entry += " " + line if entry else line
            if len(entry) > 65536:
                break
            if ";" not in entry:
                continue
            instance = _COMPONENT.match(entry)
            if not instance or entry.count(";") != 1 or not entry.endswith(";"):
                break
            key, master = instance.groups()
            if key in cells:
                break
            pos = _POSITION.search(entry)
            if pos:
                status, x, y, orientation = pos.groups()
                cells[key] = master, status, int(x), int(y), orientation
            elif re.search(r"\+\s+(PLACED|FIXED|COVER)\b", entry):
                break
            else:
                cells[key] = master, "UNPLACED", 0, 0, ""
            entry = ""
    raise ValueError("unsupported or incomplete DEF components")


def _changes(before: Path, after: Path, *, displacement: bool) -> dict:
    design, dbu, inputs = _components(before)
    target, units, outputs = _components(after)
    if design != target or dbu != units:
        raise ValueError("different design or units")
    distances = []
    matched = changed = fixed = 0
    for key, cell in outputs.items():
        original = inputs.get(key)
        if original is None:
            continue
        matched += 1
        changed += cell[0] != original[0]
        if original[1] in {"FIXED", "COVER"}:
            fixed += cell[1:] != original[1:]
        elif displacement and original[1] == cell[1] == "PLACED":
            distances.append(abs(cell[2] - original[2]) + abs(cell[3] - original[3]))
    result = {
        "matched_instances": matched,
        "added_instances": len(outputs) - matched,
        "removed_instances": len(inputs) - matched,
        "changed_masters": changed,
        "fixed_placement_changes": fixed,
        "dbu_per_micron": dbu,
    }
    if displacement:
        result["displacement_samples"] = len(distances)
        if distances:
            distances.sort()
            result["displacement_p95_um"] = distances[ceil(len(distances) * 0.95) - 1] / dbu
            result["displacement_max_um"] = distances[-1] / dbu
    return result


def phase_actions(step: WorkspaceStep, workspace: Path) -> dict:
    result: dict = {}
    try:
        root = workspace.resolve()
        before, after = step.input.def_, step.output.def_
        if (
            before
            and after
            and before.resolve() != after.resolve()
            and all(
                path.resolve().is_relative_to(root) and path.is_file() for path in (before, after)
            )
        ):
            result.update(_changes(before, after, displacement=step.name == StepEnum.CTS))
            result["input_def"] = before.resolve().relative_to(root).as_posix()
            result["output_def"] = after.resolve().relative_to(root).as_posix()
    except (ValueError, IndexError, EOFError, OSError, RuntimeError, zlib.error):
        result["reason"] = "unsupported_or_incomplete_def"
    if "matched_instances" not in result:
        result.setdefault("reason", "missing_or_unverified_def_pair")
    return result
