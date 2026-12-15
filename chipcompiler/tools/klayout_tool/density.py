"""KLayout dummy fill (``filler.rb``) and metal/FEOL density check (``ics55_density.drc``).

Implements the Wave 2 ``dummy_fill`` and ``density_check`` post-harden step
handlers dispatched by :mod:`chipcompiler.tools.klayout_tool.runner`.
"""

import logging
from pathlib import Path
from typing import Final

from chipcompiler.data import EccStep, ToolName, Workspace
from chipcompiler.tools.klayout_tool.cli import run_klayout_batch
from chipcompiler.tools.klayout_tool.lyrdb import LyrdbReport, parse_lyrdb
from chipcompiler.utility import json_write

logger = logging.getLogger(__name__)

DEFAULT_DENSITY_WINDOW_STEP_UM: Final[float] = 75.0
DEFAULT_KLAYOUT_TIMEOUT_S: Final[int] = 3600


def _resolve_step_dir(step: EccStep) -> Path:
    if step.directory is None:
        raise ValueError(f"{step.name}: step directory is not configured")
    return Path(step.directory)


def _resolve_design_name(workspace: Workspace, step_name: str) -> str:
    design = getattr(workspace, "design", None)
    name = (getattr(design, "name", "") or "").strip()
    if not name:
        raise ValueError(f"{step_name}: workspace.design.name is not configured")
    return name


def _resolve_input_gds(step: EccStep) -> Path:
    raw = getattr(step.input, "gds", None)
    if raw is None:
        raise FileNotFoundError(f"{step.name}: input GDS is not configured")
    path = Path(raw)
    if not path.is_file() or path.stat().st_size == 0:
        raise FileNotFoundError(f"{step.name}: input GDS is missing or empty: {path}")
    return path


def _resolve_pdk_file(workspace: Workspace, attr: str, label: str, step_name: str) -> Path:
    pdk = getattr(workspace, "pdk", None)
    raw = getattr(pdk, attr, None) if pdk is not None else None
    if raw is None:
        raise FileNotFoundError(f"{step_name}: workspace.pdk.{attr} ({label}) is not configured")
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"{step_name}: {label} not found: {path}")
    return path


def _rel_to_step(step_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(step_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def _step_option(workspace: Workspace, step_name: str, key: str) -> object | None:
    params = getattr(workspace, "parameters", None)
    data = getattr(params, "data", None)
    if not isinstance(data, dict):
        return None
    section = data.get(step_name)
    if isinstance(section, dict) and key in section:
        return section[key]
    klayout_section = data.get(ToolName.KLAYOUT.value)
    if isinstance(klayout_section, dict):
        nested = klayout_section.get(step_name)
        if isinstance(nested, dict) and key in nested:
            return nested[key]
    return None


def _positive_float_option(
    workspace: Workspace,
    step_name: str,
    key: str,
    default: float,
) -> float:
    raw = _step_option(workspace, step_name, key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{step_name}: {key} must be a positive number, got {raw!r}")
    value = float(raw)
    if value <= 0.0:
        raise ValueError(f"{step_name}: {key} must be positive, got {value}")
    return value


def _positive_int_option(
    workspace: Workspace,
    step_name: str,
    key: str,
    default: int,
) -> int:
    raw = _step_option(workspace, step_name, key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(f"{step_name}: {key} must be a positive integer, got {raw!r}")
    return raw


def _inspect_filled_gds(gds_path: Path, topcell: str) -> dict[str, int]:
    """Verify filled GDS readability, topcell existence, and count fill instances."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds_path))
    top = layout.cell(topcell)
    if top is None:
        raise ValueError(f"dummy_fill: top cell {topcell!r} not found in filled GDS: {gds_path}")

    counts: dict[str, int] = {}
    for inst in top.each_inst():
        child = layout.cell(inst.cell_index)
        if child is None:
            continue
        name = child.name
        if name.endswith("_DM_FILL"):
            tile_count = sum(sub_inst.size() for sub_inst in child.each_inst()) * inst.size()
            counts[name] = counts.get(name, 0) + tile_count
        elif name.startswith("DUMMY_"):
            counts[name] = counts.get(name, 0) + inst.size()
    return dict(sorted(counts.items()))


def _format_density_summary(
    *,
    design_name: str,
    report: LyrdbReport,
    input_gds: Path,
    deck: Path,
    report_lyrdb: Path,
    window_step: float,
) -> str:
    status = "CLEAN" if report.total_violations == 0 else "FAILED"
    lines = [
        f"Density Check Summary ({design_name})",
        "=" * 60,
        f"Status          : {status}",
        f"Total Violations: {report.total_violations}",
        f"Window Step (um): {window_step:g}",
        f"Input GDS       : {input_gds}",
        f"Density Deck    : {deck}",
        f"Report LYRDB    : {report_lyrdb}",
        "",
    ]
    if report.by_category:
        lines.append("Violations by Rule:")
        for rule, count in sorted(report.by_category.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {rule}: {count}")
    else:
        lines.append("Violations by Rule: none")
    return "\n".join(lines) + "\n"


def run_dummy_fill(workspace: Workspace, step: EccStep) -> bool:
    """Run KLayout dummy fill (``filler.rb``) without modifying the pre-fill GDS."""
    step_dir = _resolve_step_dir(step)
    design_name = _resolve_design_name(workspace, step.name)
    input_gds = _resolve_input_gds(step)
    filler_script = _resolve_pdk_file(
        workspace,
        "klayout_filler_script",
        "KLayout dummy filler script",
        step.name,
    )

    output_dir = Path(step.output.dir) if step.output.dir else step_dir / "output"
    output_gds = (
        Path(step.output.gds)
        if step.output.gds is not None
        else output_dir / f"{design_name}_{step.name}.gds"
    )
    if output_gds.resolve() == input_gds.resolve():
        raise ValueError(
            f"{step.name}: output GDS path must differ from pre-fill input GDS: {output_gds}"
        )

    log_path = (
        Path(step.log.file) if step.log.file is not None else step_dir / "log" / f"{step.name}.log"
    )
    feature_step = (
        Path(step.feature.step)
        if step.feature.step is not None
        else step_dir / "feature" / f"{step.name}.step.json"
    )

    output_gds.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    feature_step.parent.mkdir(parents=True, exist_ok=True)
    feature_step.unlink(missing_ok=True)

    timeout_s = _positive_int_option(workspace, step.name, "timeout_s", DEFAULT_KLAYOUT_TIMEOUT_S)
    rd_vars: dict[str, str] = {
        "input": str(input_gds),
        "output": str(output_gds),
        "topcell": design_name,
    }
    threads_opt = _step_option(workspace, step.name, "threads")
    if threads_opt is not None:
        threads = _positive_int_option(workspace, step.name, "threads", 1)
        rd_vars["threads"] = str(threads)

    completed = run_klayout_batch(
        script=filler_script,
        rd_vars=rd_vars,
        log_path=log_path,
        timeout_s=timeout_s,
    )
    if completed.returncode != 0:
        logger.error(
            "%s failed with KLayout exit code %s (see %s)",
            step.name,
            completed.returncode,
            log_path,
        )
        return False

    if not output_gds.is_file() or output_gds.stat().st_size == 0:
        logger.error("%s did not produce a non-empty output GDS: %s", step.name, output_gds)
        return False

    try:
        fill_instances_by_cell = _inspect_filled_gds(output_gds, design_name)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.error("%s output GDS verification failed: %s", step.name, exc)
        return False

    payload = {
        "schema_version": 1,
        "step": step.name,
        "tool": ToolName.KLAYOUT.value,
        "topcell": design_name,
        "input_gds": str(input_gds),
        "output_gds": _rel_to_step(step_dir, output_gds),
        "script": str(filler_script),
        "fill_instances_by_cell": fill_instances_by_cell,
        "total_fill_instances": sum(fill_instances_by_cell.values()),
    }
    json_write(str(feature_step), payload)
    return True


def run_density_check(workspace: Workspace, step: EccStep) -> bool:
    """Run KLayout density check (``ics55_density.drc``) and emit fail-closed summary."""
    step_dir = _resolve_step_dir(step)
    design_name = _resolve_design_name(workspace, step.name)
    input_gds = _resolve_input_gds(step)
    density_deck = _resolve_pdk_file(
        workspace,
        "klayout_density_deck",
        "KLayout density DRC deck",
        step.name,
    )

    report_dir = Path(step.report.dir) if step.report.dir else step_dir / "report"
    report_lyrdb = report_dir / f"{design_name}_density.lyrdb"
    summary_rpt = report_dir / "density_summary.rpt"
    log_path = (
        Path(step.log.file) if step.log.file is not None else step_dir / "log" / f"{step.name}.log"
    )
    feature_step = (
        Path(step.feature.step)
        if step.feature.step is not None
        else step_dir / "feature" / f"{step.name}.step.json"
    )

    report_dir.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    feature_step.parent.mkdir(parents=True, exist_ok=True)
    report_lyrdb.unlink(missing_ok=True)
    feature_step.unlink(missing_ok=True)

    window_step = _positive_float_option(
        workspace,
        step.name,
        "window_step",
        DEFAULT_DENSITY_WINDOW_STEP_UM,
    )
    timeout_s = _positive_int_option(workspace, step.name, "timeout_s", DEFAULT_KLAYOUT_TIMEOUT_S)

    rd_vars: dict[str, str] = {
        "input": str(input_gds),
        "topcell": design_name,
        "report": str(report_lyrdb),
        "window_step": f"{window_step:g}",
    }
    threads_opt = _step_option(workspace, step.name, "threads")
    if threads_opt is not None:
        threads = _positive_int_option(workspace, step.name, "threads", 1)
        rd_vars["thr"] = str(threads)

    completed = run_klayout_batch(
        script=density_deck,
        rd_vars=rd_vars,
        log_path=log_path,
        timeout_s=timeout_s,
    )
    if completed.returncode != 0:
        logger.error(
            "%s failed with KLayout exit code %s (see %s)",
            step.name,
            completed.returncode,
            log_path,
        )
        return False

    try:
        report = parse_lyrdb(report_lyrdb)
    except ValueError as exc:
        logger.error("%s failed to parse density .lyrdb report: %s", step.name, exc)
        return False

    summary_rpt.write_text(
        _format_density_summary(
            design_name=design_name,
            report=report,
            input_gds=input_gds,
            deck=density_deck,
            report_lyrdb=report_lyrdb,
            window_step=window_step,
        ),
        encoding="utf-8",
    )

    violations_by_rule = dict(sorted(report.by_category.items(), key=lambda kv: (-kv[1], kv[0])))
    payload = {
        "schema_version": 1,
        "step": step.name,
        "tool": ToolName.KLAYOUT.value,
        "topcell": design_name,
        "input_gds": str(input_gds),
        "deck": str(density_deck),
        "report_lyrdb": _rel_to_step(step_dir, report_lyrdb),
        "summary_report": _rel_to_step(step_dir, summary_rpt),
        "window_step": window_step,
        "total_violations": report.total_violations,
        "violations_by_rule": violations_by_rule,
        "clean": report.total_violations == 0,
    }
    json_write(str(feature_step), payload)
    return True
