"""Capture committed actions once on success, never during an analysis refresh."""

import gzip
import re
import zlib
from math import ceil
from pathlib import Path

from chipcompiler.data import WorkspaceStep
from chipcompiler.tools.ecc.feature_evidence import count
from chipcompiler.utility import json_read

ACTION_STEPS = {"preplace", "diff_opt", "diff_sizing", "legalization", "timing_optimization"}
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
            result.update(_changes(before, after, displacement=step.name == "legalization"))
            result["input_def"] = before.resolve().relative_to(root).as_posix()
            result["output_def"] = after.resolve().relative_to(root).as_posix()
    except (ValueError, IndexError, EOFError, OSError, RuntimeError, zlib.error):
        result["reason"] = "unsupported_or_incomplete_def"
    if "matched_instances" not in result:
        result.setdefault("reason", "missing_or_unverified_def_pair")

    if step.name in {"diff_sizing", "diff_opt"} and step.directory:
        step_dir = step.directory
        try:
            step_root = step_dir.resolve()
        except (OSError, RuntimeError):
            return result
        path = None
        for candidate in (
            step_dir / "feature" / "debug" / step.name / f"{step.name}_summary.json.gz",
            step_dir / "feature" / "debug" / step.name / f"{step.name}_summary.json",
            step_dir / "data" / step.name / f"{step.name}_summary.json",
        ):
            try:
                if candidate.resolve().is_relative_to(step_root) and candidate.is_file():
                    path = candidate
                    break
            except (OSError, RuntimeError):
                continue
        if path is not None:
            summary_rel = path.relative_to(step_dir).as_posix()
            data = json_read(path)
            if not isinstance(data, dict) or data.get("status") != "ok":
                return result
            if step.name == "diff_opt":
                # The earlier diff_opt_flow_summary only describes a request.
                # This terminal report follows native commit, rebuild and legalization.
                commit = data.get("commit")
                if (
                    data.get("flow_kind") == "diff_opt"
                    and data.get("legal") is True
                    and isinstance(commit, dict)
                ):
                    result.update(terminal_legal=True, summary=summary_rel)
                    if commit.get("status") == "accepted":
                        requested = count(
                            commit.get("requested_action_count", commit.get("action_count"))
                        )
                        accepted = count(
                            commit.get("accepted_action_count", commit.get("accepted_count"))
                        )
                        rejected = count(
                            commit.get("rejected_action_count", commit.get("rejected_count", 0))
                        )
                        failed = count(
                            commit.get("failed_action_count", commit.get("failed_count", 0))
                        )
                        if (
                            commit.get("ok") is not False
                            and requested is not None
                            and accepted is not None
                            and requested > 0
                            and accepted == requested
                            and rejected == 0
                            and failed == 0
                        ):
                            result.update(
                                buffer_actions_requested=requested, buffer_actions_accepted=accepted
                            )
                    elif commit.get("status") == "skipped":
                        requested = count(
                            commit.get("requested_action_count", commit.get("action_count", 0))
                        )
                        accepted = count(
                            commit.get("accepted_action_count", commit.get("accepted_count", 0))
                        )
                        if requested == 0 and accepted == 0:
                            result["buffer_commit_skipped"] = True
                return result
            if (
                isinstance(data, dict)
                and data.get("artifact") == step.name
                and data.get("artifact_version") == 1
                and data.get("status") == "ok"
            ):
                commit = data.get("sizing_commit")
                if isinstance(commit, dict) and commit.get("ok") is True:
                    requested = count(commit.get("requested_count"))
                    accepted = count(commit.get("accepted_count"))
                    if requested is not None and accepted is not None and accepted <= requested:
                        result.update(
                            requested_count=requested,
                            accepted_count=accepted,
                            timing_rc_mode=data.get("timing_rc_mode"),
                            summary=summary_rel,
                        )
    return result
