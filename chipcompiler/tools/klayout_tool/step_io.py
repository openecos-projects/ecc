"""What every KLayout post-harden step shares: its top cell, step files, options,
batch run and step summary JSON.

Every helper fails closed: a missing input, an invalid option, a failed KLayout
run or an unwritten summary raises, so the flow records the step as failed with
that reason instead of passing on stale or partial outputs.
"""

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.klayout_tool.cli import run_klayout_batch
from chipcompiler.utility import json_write

#: Schema version of the ``<step>.step.json`` summary every KLayout step writes.
STEP_JSON_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class StepFiles:
    """The paths of one KLayout step, as its builder laid them out."""

    directory: Path
    output_gds: Path
    data_dir: Path
    report_dir: Path
    feature_json: Path
    log: Path

    def relative(self, path: Path) -> str:
        """*path* relative to the step directory, as the step summary records it."""
        return path.resolve().relative_to(self.directory.resolve()).as_posix()


def step_files(step: EccStep) -> StepFiles:
    """The step's paths; raises ``ValueError`` naming the first one left unset."""
    paths = {
        "directory": step.directory,
        "output.gds": step.output.gds,
        "data.dir": step.data.dir,
        "report.dir": step.report.dir,
        "feature.step": step.feature.step,
        "log.file": step.log.file,
    }
    for label, path in paths.items():
        if path is None:
            raise ValueError(f"{step.name}: step {label} is not configured")
    files = StepFiles(*(Path(str(path)) for path in paths.values()))
    for directory in (files.output_gds.parent, files.data_dir, files.report_dir):
        directory.mkdir(parents=True, exist_ok=True)
    files.feature_json.parent.mkdir(parents=True, exist_ok=True)
    return files


def top_cell(workspace: Workspace) -> str:
    """The layout's top cell: the design's top module, else its name."""
    cell = (workspace.design.top_module or workspace.design.name).strip()
    if not cell:
        raise ValueError("workspace design has neither a top module nor a name")
    return cell


def input_gds(step: EccStep) -> Path:
    """The step's non-empty input GDS."""
    if step.input.gds is None:
        raise ValueError(f"{step.name}: step input GDS is not configured")
    path = Path(step.input.gds)
    if not path.is_file() or path.stat().st_size == 0:
        raise FileNotFoundError(f"{step.name}: input GDS is missing or empty: {path}")
    return path


def pdk_file(workspace: Workspace, attr: str) -> Path:
    """The existing PDK file at ``workspace.pdk.<attr>``."""
    raw = getattr(workspace.pdk, attr)
    if raw is None:
        raise ValueError(f"PDK {attr} is not configured")
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"PDK {attr} not found: {path}")
    return path


def step_options(workspace: Workspace, step_name: str) -> Mapping[str, object]:
    """The step's registered options, ``parameters[<step>]`` (``<step>.<option>`` keys)."""
    options = workspace.parameters.data.get(step_name, {})
    if not isinstance(options, Mapping):
        raise ValueError(f"{step_name} options must be a table, not {type(options).__name__}")
    return options


def bool_option(options: Mapping[str, object], key: str, *, default: bool) -> bool:
    value = options.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"option {key} must be a boolean, not {value!r}")
    return value


def positive_int_option(options: Mapping[str, object], key: str, *, default: int) -> int:
    value = options.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"option {key} must be a positive integer, not {value!r}")
    return value


def positive_float_option(options: Mapping[str, object], key: str, *, default: float) -> float:
    value = options.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"option {key} must be a positive number, not {value!r}")
    return float(value)


def choice_option(
    options: Mapping[str, object], key: str, *, choices: tuple[str, ...], default: str
) -> str:
    value = options.get(key, default)
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"option {key} must be one of {', '.join(choices)}, not {value!r}")
    return value


def discard(*paths: Path) -> None:
    """Remove earlier outputs, so a failed rerun cannot leave them looking current."""
    for path in paths:
        path.unlink(missing_ok=True)


def run_batch(script: Path, rd_vars: Mapping[str, str], log: Path, timeout_s: int) -> None:
    """Run a KLayout batch script; raises unless it exits with status 0."""
    try:
        completed = run_klayout_batch(script, rd_vars, log, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"KLayout {script.name} timed out after {timeout_s} s") from None
    if completed.returncode != 0:
        raise RuntimeError(
            f"KLayout {script.name} exited with status {completed.returncode} (log: {log})"
        )


def write_step_json(
    workspace: Workspace, step: EccStep, files: StepFiles, payload: Mapping[str, object]
) -> None:
    """Write the step summary atomically, under the fields every KLayout step records."""
    document = {
        "schema_version": STEP_JSON_SCHEMA_VERSION,
        "step": step.name,
        "tool": step.tool,
        "top_cell": top_cell(workspace),
        **payload,
    }
    if not json_write(files.feature_json, document, indent=2):
        raise OSError(f"{step.name}: could not write {files.feature_json}")
