"""Extract advisory power-grid facts from the native EMIR reports."""

import csv
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.utility.json import finite_number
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


def read_emir_facts(
    workspace_root: Path, directories: StepDirectories, flow_states: Mapping[str, str]
) -> EmirFacts | None:
    if flow_states.get(StepEnum.EMIR.value) != StateEnum.Success.value:
        return None
    return read_emir_report(workspace_root, directories.path(StepEnum.EMIR.value) / "report")
