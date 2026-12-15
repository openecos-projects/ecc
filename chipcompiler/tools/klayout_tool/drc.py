"""Post-harden full-mask GDS DRC and GDS antenna checks via KLayout batch."""

import json
import logging
import subprocess
from collections.abc import Mapping
from pathlib import Path

from chipcompiler.data import EccStep, SkippableStepEnum, ToolName, Workspace
from chipcompiler.data.step_parameters import step_values
from chipcompiler.tools.klayout_tool.cli import run_klayout_batch
from chipcompiler.tools.klayout_tool.lyrdb import LyrdbReport, parse_lyrdb

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_S = 3600


def _bool_rd(value: object, *, default: bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return "true"
        if lowered in {"false", "0", "no", "off"}:
            return "false"
    return "true" if default else "false"


def _int_option(value: object, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return default
        return parsed if parsed > 0 else default
    return default


def _step_options(workspace: Workspace, step_name: str) -> dict[str, object]:
    raw_params = getattr(workspace, "parameters", None)
    params_data = getattr(raw_params, "data", raw_params)
    if not isinstance(params_data, Mapping):
        return {}
    options: dict[str, object] = {}
    direct = params_data.get(step_name)
    if isinstance(direct, Mapping):
        options.update({str(k): v for k, v in direct.items()})
    scoped = step_values(params_data).get(step_name)
    if scoped:
        options.update(scoped)
    return options


def _resolve_input_gds(step: EccStep, step_name: str) -> Path | None:
    raw = step.input.gds
    if raw is None:
        logger.error("%s: input GDS is not configured on step.input.gds", step_name)
        return None
    gds_path = Path(raw)
    if not gds_path.is_file() or gds_path.stat().st_size == 0:
        logger.error("%s: input GDS is missing or empty: %s", step_name, gds_path)
        return None
    return gds_path


def _resolve_deck(workspace: Workspace, deck_attr: str, step_name: str) -> Path | None:
    pdk = getattr(workspace, "pdk", None)
    raw = getattr(pdk, deck_attr, None) if pdk is not None else None
    if raw is None:
        logger.error("%s: workspace.pdk.%s is not configured", step_name, deck_attr)
        return None
    deck_path = Path(raw)
    if not deck_path.is_file():
        logger.error("%s: KLayout deck not found: %s", step_name, deck_path)
        return None
    return deck_path


def _design_name(workspace: Workspace, step_name: str) -> str | None:
    design = getattr(workspace, "design", None)
    name = (getattr(design, "name", None) or "").strip()
    if not name:
        logger.error("%s: workspace.design.name is required", step_name)
        return None
    return name


def _step_rel_posix(step_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(step_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def format_lyrdb_summary(
    *,
    title: str,
    top_cell: str,
    input_gds: Path,
    deck: Path,
    report_lyrdb: Path,
    report: LyrdbReport,
) -> str:
    """Format a human-readable rule-by-rule breakdown sorted by count descending."""
    status = "CLEAN" if report.total_violations == 0 else "VIOLATIONS"
    lines = [
        f"=== {title} ===",
        f"Top cell:         {top_cell}",
        f"Input GDS:        {input_gds}",
        f"Deck:             {deck}",
        f"Report (.lyrdb):  {report_lyrdb}",
        f"Status:           {status}",
        f"Total violations: {report.total_violations}",
        "",
    ]
    if not report.by_category:
        lines.append("No violations reported.")
    else:
        lines.append("Violations by rule:")
        sorted_rules = sorted(
            report.by_category.items(),
            key=lambda item: (-item[1], item[0]),
        )
        rule_width = max(len("Rule"), *(len(rule) for rule, _ in sorted_rules))
        lines.append(f"  {'Rule':<{rule_width}}  Count")
        lines.append(f"  {'-' * rule_width}  -----")
        for rule, count in sorted_rules:
            lines.append(f"  {rule:<{rule_width}}  {count}")
    return "\n".join(lines) + "\n"


def _run_lyrdb_check(
    workspace: Workspace,
    step: EccStep,
    *,
    step_name: str,
    title: str,
    deck_attr: str,
    report_suffix: str,
    extra_rd_vars: Mapping[str, str],
    timeout_s: int,
) -> bool:
    if step.directory is None:
        logger.error("%s: step.directory is not configured", step_name)
        return False

    design_name = _design_name(workspace, step_name)
    if design_name is None:
        return False

    input_gds = _resolve_input_gds(step, step_name)
    if input_gds is None:
        return False

    deck = _resolve_deck(workspace, deck_attr, step_name)
    if deck is None:
        return False

    step_dir = Path(step.directory)
    report_dir = Path(step.report.dir) if step.report.dir is not None else step_dir / "report"
    feature_dir = Path(step.feature.dir) if step.feature.dir is not None else step_dir / "feature"
    log_dir = Path(step.log.dir) if step.log.dir is not None else step_dir / "log"
    for directory in (step_dir, report_dir, feature_dir, log_dir):
        directory.mkdir(parents=True, exist_ok=True)

    lyrdb_path = report_dir / f"{design_name}_{report_suffix}.lyrdb"
    summary_rpt_path = report_dir / f"{report_suffix}_summary.rpt"
    step_json_path = feature_dir / f"{step_name}.step.json"
    log_path = log_dir / f"{step_name}_klayout.log"

    # Fail-closed: clear stale outputs before running so a crash cannot reuse old results.
    for stale in (lyrdb_path, step_json_path):
        if stale.exists():
            stale.unlink()

    rd_vars: dict[str, str] = {
        "input": str(input_gds),
        "topcell": design_name,
        "report": str(lyrdb_path),
        **extra_rd_vars,
    }

    try:
        completed = run_klayout_batch(
            deck,
            rd_vars,
            log_path,
            timeout_s=timeout_s,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        logger.error("%s: KLayout batch invocation failed: %s", step_name, exc)
        return False

    if completed.returncode != 0:
        logger.error(
            "%s: KLayout exited with status %d (log: %s)",
            step_name,
            completed.returncode,
            log_path,
        )
        return False

    try:
        parsed = parse_lyrdb(lyrdb_path)
    except ValueError as exc:
        logger.error("%s: failed to parse .lyrdb output: %s", step_name, exc)
        return False

    violations_by_rule = dict(
        sorted(parsed.by_category.items(), key=lambda item: (-item[1], item[0]))
    )
    summary_text = format_lyrdb_summary(
        title=title,
        top_cell=design_name,
        input_gds=input_gds,
        deck=deck,
        report_lyrdb=lyrdb_path,
        report=parsed,
    )
    summary_rpt_path.write_text(summary_text, encoding="utf-8")

    payload = {
        "schema_version": 1,
        "step": step_name,
        "tool": ToolName.KLAYOUT.value,
        "top_cell": design_name,
        "input_gds": str(input_gds),
        "deck": str(deck),
        "report_lyrdb": _step_rel_posix(step_dir, lyrdb_path),
        "report_summary": _step_rel_posix(step_dir, summary_rpt_path),
        "total_violations": parsed.total_violations,
        "violations_by_rule": violations_by_rule,
        "clean": parsed.total_violations == 0,
    }
    step_json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return True


def run_gds_drc(workspace: Workspace, step: EccStep) -> bool:
    """Run full-mask GDS DRC using ``workspace.pdk.klayout_drc_deck``."""
    step_name = SkippableStepEnum.GDS_DRC.value
    options = _step_options(workspace, step_name)
    extra_rd_vars = {
        "feol": _bool_rd(options.get("feol"), default=True),
        "beol": _bool_rd(options.get("beol"), default=True),
        "offgrid": _bool_rd(options.get("offgrid"), default=True),
    }
    timeout_s = _int_option(options.get("timeout_s"), default=_DEFAULT_TIMEOUT_S)
    return _run_lyrdb_check(
        workspace,
        step,
        step_name=step_name,
        title="Full-Mask GDS DRC Summary",
        deck_attr="klayout_drc_deck",
        report_suffix="gds_drc",
        extra_rd_vars=extra_rd_vars,
        timeout_s=timeout_s,
    )


def run_gds_antenna(workspace: Workspace, step: EccStep) -> bool:
    """Run mask-level GDS antenna check using ``workspace.pdk.klayout_antenna_deck``."""
    step_name = SkippableStepEnum.GDS_ANTENNA.value
    options = _step_options(workspace, step_name)
    timeout_s = _int_option(options.get("timeout_s"), default=_DEFAULT_TIMEOUT_S)
    return _run_lyrdb_check(
        workspace,
        step,
        step_name=step_name,
        title="GDS Antenna Check Summary",
        deck_attr="klayout_antenna_deck",
        report_suffix="gds_antenna",
        extra_rd_vars={},
        timeout_s=timeout_s,
    )
