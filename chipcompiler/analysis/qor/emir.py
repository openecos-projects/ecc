"""Extract advisory power-grid facts from the native EMIR reports."""

import csv
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from chipcompiler.data.artifacts.names import technology_is_synthetic
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.paths import workspace_config_key_path
from chipcompiler.utility.json import JsonObject, finite_number, json_read, json_read_object
from chipcompiler.utility.path import path_is_within


@dataclass(frozen=True)
class EmirFacts:
    # NOTE: fields named *_pct store fractions in [0, 1], not percentages in [0, 100].
    # The _pct suffix is retained for backward compatibility with Schema v3 and
    # existing consumers. Consider renaming in a future major version.
    max_ir_drop_pct: float | None = None
    vdd_worst_drop_pct: float | None = None
    vss_worst_bounce_pct: float | None = None
    ir_source_path: str | None = None
    em_violations: int | None = None
    em_evaluated: int | None = None
    em_applicable: int | None = None
    em_coverage_percent: float | None = None
    em_source_path: str | None = None
    is_synthetic: bool = False
    exploratory: bool = False
    supply_power_coverage: float | None = None

    @property
    def advisory_only(self) -> bool:
        return (
            self.is_synthetic
            or self.exploratory
            or (self.supply_power_coverage is not None and self.supply_power_coverage < 0.95)
        )


def _samples(path: Path) -> Iterator[tuple[float, float]]:
    with path.open() as stream:
        for line in stream:
            fields = line.split()
            if len(fields) < 4:
                continue
            try:
                v, ideal = float(fields[0]), float(fields[1])
            except ValueError:
                continue
            if finite_number(v) is not None and finite_number(ideal) is not None:
                yield v, ideal


def _ir_facts(root: Path, path: Path) -> EmirFacts:
    if not path_is_within(path, root) or not path.is_file():
        return EmirFacts()
    drop = bounce_v = nominal = None
    try:
        for index, (voltage, ideal) in enumerate(_samples(path), start=1):
            if ideal > 0:
                # Use the lowest measured supply to normalize ground bounce on multi-rail designs.
                nominal = min(nominal, ideal) if nominal is not None else ideal
                drop = max(drop or 0.0, min(1.0, (ideal - voltage) / ideal))
            elif ideal == 0:
                bounce_v = max(bounce_v or 0.0, abs(voltage))
            # Native text is worst-first. Keep looking past the normal scan
            # limit if the other rail has not appeared yet.
            if index >= 50_000 and drop is not None and bounce_v is not None:
                break
    except (ValueError, OSError):
        return EmirFacts()
    bounce = min(1.0, bounce_v / nominal) if bounce_v is not None and nominal else None
    # Discard subtraction roundoff at advisory boundaries (e.g. 1.0 - 0.95).
    drop = round(drop, 15) if drop is not None else None
    worst = max((x for x in (drop, bounce) if x is not None), default=None)
    return EmirFacts(
        worst, drop, bounce, path.relative_to(root).as_posix() if worst is not None else None
    )


def read_emir_report(root: Path, report: Path) -> EmirFacts:
    if not path_is_within(report, root):
        return EmirFacts()
    ir = _ir_facts(root, report / "ir.rpt")
    path = report / "em_summary.csv"
    if path_is_within(path, root):
        try:
            with path.open(newline="") as stream:
                row = next(csv.DictReader(stream), {})
            violations, evaluated, applicable = (
                int(row[k]) for k in ("violations", "evaluated", "applicable")
            )
            coverage = float(row["coverage_percent"])
            if min(violations, evaluated, applicable) >= 0 and 0 <= coverage <= 100:
                return replace(
                    ir,
                    em_violations=violations,
                    em_evaluated=evaluated,
                    em_applicable=applicable,
                    em_coverage_percent=coverage,
                    em_source_path=path.relative_to(root).as_posix(),
                )
        except (ValueError, KeyError, TypeError, OSError, csv.Error):
            pass
    return ir


def _detect_synthetic_emir(workspace_root: Path, emir_dir: Path) -> bool:
    """Detect whether EMIR used the packaged placeholder technology file."""
    checklist = emir_dir / CHECKLIST_FILENAME
    if path_is_within(checklist, workspace_root) and checklist.is_file():
        data = json_read(checklist)
        items = data.get("checklist") if isinstance(data, dict) else None
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("id") == "quality.emir.technology":
                    summary = str(item.get("summary") or "").lower()
                    if (
                        item.get("state") == "warning"
                        or "placeholder" in summary
                        or "synthetic" in summary
                    ):
                        return True

    emir_cfg = workspace_config_key_path(workspace_root, StepEnum.EMIR.value)
    if emir_cfg and path_is_within(emir_cfg, workspace_root) and emir_cfg.is_file():
        data = json_read(emir_cfg)
        technology = data.get("technology_file_path") if isinstance(data, dict) else None
        if isinstance(technology, str) and technology_is_synthetic(technology):
            return True

    return False


def read_emir_facts(
    workspace_root: Path, directories: StepDirectories, flow_states: Mapping[str, str]
) -> EmirFacts | None:
    if flow_states.get(StepEnum.EMIR.value) != StateEnum.Success.value:
        return None
    emir_dir = directories.path(StepEnum.EMIR.value)
    facts = read_emir_report(workspace_root, emir_dir / "report")
    step_json = emir_dir / "feature" / "emir.step.json"
    emir = JsonObject()
    if path_is_within(step_json, workspace_root) and step_json.is_file():
        emir = json_read_object(step_json).get_obj("emir")
    supply = emir.get_obj("supply_coverage")
    percent = finite_number(supply.get("coverage_percent"))
    return replace(
        facts,
        is_synthetic=emir.get("technology_is_synthetic") is True
        or _detect_synthetic_emir(workspace_root, emir_dir),
        exploratory=emir.get("exploratory") is True or supply.get("allow_unmapped_pg_pins") is True,
        supply_power_coverage=percent / 100
        if percent is not None
        else finite_number(emir.get("supply_power_coverage")),
    )
